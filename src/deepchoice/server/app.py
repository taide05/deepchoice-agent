import asyncio
import json
import time
import uuid
from contextlib import asynccontextmanager

from .env_config import load_environment, output_dir

load_environment()

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import (
    JSONResponse,
    PlainTextResponse,
    Response,
    StreamingResponse,
)

from ..agents.orchestrator import ChiefEditorAgent, _get_sqlite_saver
from ..formats.citations import build_toc, inject_citations, number_sources
from ..formats.comparison_matrix import render as render_comparison_matrix
from ..formats.evidence_first import render as render_evidence_first
from ..formats.pdf import render_pdf
from ..formats.what_why_how import render as render_what_why_how
from ..utils.views import print_agent_output
from .admission import AdmissionController, AdmissionRejected, AdmissionSettings
from .clarify_routes import router as clarify_router
from .metrics import CONTENT_TYPE, Metrics, MetricsMiddleware
from .resume import (
    REASON_ALREADY_COMPLETE,
    REASON_ATTEMPTS_EXHAUSTED,
    REASON_NO_CHECKPOINT,
    REASON_NO_RUN_RECORD,
    REASON_SCHEMA_MISMATCH,
    build_resume_info,
    build_resume_metadata,
    read_task_run_state,
    resume_enabled,
)
from .security import ApiSecurityMiddleware, client_identity
from .snapshot_store import (
    list_history,
    load_failed_snapshot,
    load_snapshot,
    save_failed_snapshot,
    save_report,
    save_snapshot,
)

OUTPUT_DIR = output_dir()
_active_tasks: dict[str, dict] = {}
# One process-wide registry: /metrics renders it and the request middleware fills
# it. Kept beside the app so tests can construct a separate Metrics instance
# without touching process state.
_METRICS = Metrics()
FORMAT_RENDERERS = {
    "what_why_how": render_what_why_how,
    "evidence_first": render_evidence_first,
    "comparison_matrix": render_comparison_matrix,
}


@asynccontextmanager
async def _app_lifespan(_app):
    """Startup recovery, and admission draining on shutdown.

    Recovery only runs when the resume feature is enabled. On shutdown the
    admission controller stops accepting work and gives every queued run a
    visible terminal failure instead of leaving it in an unknowable state.
    """
    _admission.start_accepting()
    if resume_enabled():
        try:
            from . import recovery

            recovered = await recovery.recover_interrupted_tasks(OUTPUT_DIR)
            if recovered:
                print_agent_output(
                    f"Recovered {len(recovered)} interrupted task(s): "
                    f"{', '.join(recovered[:5])}", agent="SERVER")
        except Exception as exc:
            print_agent_output(f"Interrupted-task recovery failed: {exc}",
                               agent="SERVER")
    try:
        yield
    finally:
        _begin_draining()


app = FastAPI(title="DeepChoice API", version="0.1.0", lifespan=_app_lifespan)
app.add_middleware(ApiSecurityMiddleware)
# Added after the security middleware so it is the outermost layer: unauthorized
# (401) and rate-limited (429) responses are observed, not just successful ones.
app.add_middleware(MetricsMiddleware, metrics=_METRICS)
app.include_router(clarify_router)

# Single source of truth: workflow node name -> progress phase. The 7 phase names
# match the frontend PHASES list; keep the fallback copy in frontend/app.py in sync.
NODE_TO_PHASE = {
    "query_analyzer": "query_analysis",
    "query_adapter": "query_analysis",
    "multi_retriever": "retrieval",
    "source_evaluator": "source_evaluation",
    "conflict_detector": "conflict_detection",
    "evidence_chain": "evidence_chain",
    "conclusion_synthesizer": "evidence_chain",
    "report_generator": "report_generation",
    "self_reviewer": "self_review",
}


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/metrics")
async def metrics():
    """Prometheus scrape endpoint (read-only; public like /health).

    The queue gauge is refreshed from the admission controller at scrape time, so
    ``deepchoice_queue_depth`` always agrees with the ``queued`` count `/admission`
    reports: both read the same controller state.
    """
    _METRICS.set_queue_depth(_admission.snapshot()["queued"])
    return PlainTextResponse(_METRICS.render_prometheus(), media_type=CONTENT_TYPE)


@app.get("/admission")
async def admission_status():
    """Read-only admission/queue observability (counters, not task payloads).

    Exposed so operators and the load script can observe saturation without
    inspecting server memory; the response carries task ids, queue positions and
    wait times only.
    """
    return {
        "admission": _admission.snapshot(),
        "queue": _admission.queue_details(),
        "active": _admission.active_details(),
    }


# Stream wake-up sentinels pushed by _emit/_wake into every subscriber's own
# queue (entry["subscribers"]). Data events live only in entry["events"] (single
# source, replayable) — the queues carry control signals so subscribers wake up
# without double-yielding. One queue per /stream subscription is what lets two
# concurrent subscribers both observe the terminal state.
_STREAM_TICK = object()
_STREAM_DONE = object()
_STREAM_ERROR = object()

# A wake queue carries only control signals (data lives in entry["events"]), so
# it is bounded: a slow subscriber coalesces ticks instead of accumulating one
# object per event. Terminal sentinels are never dropped. With no subscriber,
# nothing is queued at all (the wake is a no-op), so an unopened stream cannot
# grow per-task state.
_STREAM_QUEUE_MAX = 16

# One lock per task, so a double-click / retried request cannot resume the same
# task twice. The deployment is a single uvicorn worker, so an in-process lock is
# sufficient; it is released by _run_research when the resumed attempt ends.
_resume_locks: dict[str, asyncio.Lock] = {}

# reason -> (HTTP detail code, status code) for refusals the endpoint can return.
# The feature flag is checked before this mapping, so feature-disabled never
# reaches it; every reason here is a 409.
_RESUME_REASON_ERRORS = {
    REASON_ALREADY_COMPLETE: ("ALREADY_COMPLETE", 409),
    REASON_NO_RUN_RECORD: ("NOT_RESUMABLE", 409),
    REASON_SCHEMA_MISMATCH: ("SCHEMA_MISMATCH", 409),
    REASON_ATTEMPTS_EXHAUSTED: ("RESUME_EXHAUSTED", 409),
    REASON_NO_CHECKPOINT: ("NOT_RESUMABLE", 409),
}


def _current_schema_version() -> int:
    """The graph schema version this build writes/accepts (0 when unknown)."""
    try:
        import run_limits

        return int(run_limits.GRAPH_SCHEMA_VERSION)
    except Exception:
        return 0


def _task_run_state(task_id: str) -> dict:
    return read_task_run_state(OUTPUT_DIR / task_id)


def _resume_info(task_id: str) -> dict:
    return build_resume_info(
        complete_snapshot=load_snapshot(task_id),
        failed_snapshot=load_failed_snapshot(task_id),
        run_state=_task_run_state(task_id),
        current_schema_version=_current_schema_version(),
    )


def _partial_status_payload(task_id: str, error: str | None = None) -> dict:
    """Status body for a failed/cancelled task, including whether it can be resumed.

    The status comes from the persisted attempt snapshot (`_status`): a cancelled
    run must not be reported as failed, even though both are resumable.
    """
    info = _resume_info(task_id)
    partial = load_failed_snapshot(task_id) or {}
    return {
        "task_id": task_id,
        "status": partial.get("_status") or "failed",
        "error": error if error is not None else partial.get("_error", ""),
        "attempt": info["attempt"],
        "max_attempts": info["max_attempts"],
        "resumable": info["resumable"],
        "reason": info["reason"],
        "next_node": info["next_node"],
        "checkpoint_step": info["checkpoint_step"],
    }


@app.post("/research")
async def start_research(task: dict, request: Request):
    """Start a research task, subject to the admission boundary when enabled.

    Empty slot -> ``started``; queue room -> ``queued`` with the live position;
    global queue full -> 503 ``queue_full``; per-client limits -> 429. The
    checkpointer/orchestrator are created only for a run that actually starts,
    never for a queued one.
    """
    task_id = str(uuid.uuid4())
    client = client_identity(request)
    try:
        admitted = _admission.submit(task_id, task, client)
    except AdmissionRejected as exc:
        return _admission_rejection(exc)

    if admitted["status"] == "queued":
        entry = _new_task_entry(task_id, client, status="queued", task=task)
        _active_tasks[task_id] = entry
        # The position is deliberately not frozen into an event here: /stream
        # emits the live queue snapshot when the subscriber actually attaches.
        return {"task_id": task_id, "status": "queued",
                "queue_position": admitted["queue_position"]}

    try:
        checkpointer = await _get_sqlite_saver()
        orchestrator = ChiefEditorAgent(
            task,
            checkpointer=checkpointer,
            thread_id=task_id,
        )
    except Exception as exc:
        # The slot was admitted before these resources were created; a failure
        # here must release it instead of leaking global/client capacity.
        _admission.release(task_id)
        raise HTTPException(
            status_code=500,
            detail=f"could not start research: {exc}",
        ) from exc
    entry = _new_task_entry(task_id, client, status="running", task=task)
    entry["orchestrator"] = orchestrator
    _active_tasks[task_id] = entry

    # The handle is kept so a normal cancellation can reach the running task.
    entry["task"] = asyncio.create_task(
        _run_research(task_id, orchestrator))

    return {"task_id": task_id, "status": "started"}


@app.post("/research/{task_id}/cancel")
async def cancel_research(task_id: str):
    """Normal cancellation path, used by the launcher before a forced stop.

    A queued run is removed from the queue instead of being cancelled through the
    asyncio handle; both paths leave a visible terminal state. Cancelling the
    asyncio task is enough for a running run when the event loop is running. If
    the loop is blocked (which is the case the launcher's process guard exists
    for), this request times out and the guard stops the dedicated process
    instead.
    """
    entry = _active_tasks.get(task_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"no active research {task_id}")
    if entry.get("status") == "queued":
        if not _admission.cancel_queued(task_id):
            raise HTTPException(status_code=409,
                                detail=f"research {task_id} is no longer queued")
        entry["status"] = "cancelled"
        entry["error"] = "cancelled_while_queued"
        _emit(entry, {"__error__": {"detail": "cancelled_while_queued"}})
        _wake(entry, _STREAM_ERROR)
        lock = entry.get("resume_lock")
        if lock is not None and lock.locked():
            try:
                lock.release()
            except RuntimeError:
                pass
        return {"task_id": task_id, "status": "cancelled"}
    entry["cancel_requested"] = True
    task = entry.get("task")
    if task is not None and not task.done():
        task.cancel()
    return {"task_id": task_id, "status": "cancelling"}


def _format_event(event: dict) -> str:
    node_name = list(event.keys())[0]
    node_data = event[node_name]
    payload = {
        "node": node_name,
        "update": node_data,
        "phase": NODE_TO_PHASE.get(node_name),
        "ts": time.time(),
    }
    if node_name == "__error__":
        payload["detail"] = node_data.get("detail", "")
    return f"event: {node_name}\ndata: {json.dumps(payload, ensure_ascii=False, default=str)}\n\n"


def _record_failed_run(entry: dict | None) -> None:
    """Count a dispatched run that failed before ``_run_research`` could record it.

    ``_fail_before_dispatch`` and ``_run_admitted``'s start failure both leave the
    run with a terminal ``failed`` status without passing through the ``finally``
    block that normally calls ``record_run``. The run was already dispatched, so it
    belongs in ``runs_total``; queue rejections/timeouts never reach either path and
    are counted only by ``/admission``. The duration is the time since dispatch, or
    0 when the entry has no ``started_at`` (the direct, non-queued POST path).
    """
    started_at = (entry or {}).get("started_at")
    duration = max(0.0, time.monotonic() - started_at) if started_at else 0.0
    _METRICS.record_run(duration, "failed")


async def _fail_before_dispatch(task_id: str, entry: dict, detail: str) -> None:
    """Fail the task visibly when research could not be started at all.

    No graph node runs and no research outbound call is made: the run record is a
    precondition for dispatch, so a missing record is a task failure rather than a
    warning printed beside a running task.
    """
    detail = f"research not started: {detail}"
    entry["status"] = "failed"
    entry["error"] = detail
    _emit(entry, {"__error__": {"detail": detail}})
    _wake(entry, _STREAM_ERROR)
    print_agent_output(f"{detail} ({task_id})", agent="SERVER")
    # The task was dispatched but its run lifecycle never started, so the
    # _run_research finally block is skipped: count the failed run here.
    _record_failed_run(entry)
    # The research task never reaches its finally block: release the admission
    # slot here (a no-op when admission is disabled or the task was untracked).
    _admission.release(task_id)
    # The research task never ran, so its finally-block cleanup never will.
    checkpointer = getattr(entry.get("orchestrator"), "checkpointer", None)
    conn = getattr(checkpointer, "conn", None)
    if conn is not None:
        try:
            await conn.close()
        except Exception:
            pass
    try:
        import run_limits

        # Best effort only; the record itself could not be written.
        run_limits.persist_counts(str(OUTPUT_DIR / task_id))
    except Exception:
        pass
    # A resumed attempt took this lock before starting. The streaming finally
    # block never runs on this path, so release it here or the task can never be
    # resumed again in this process (every later POST would answer IN_PROGRESS).
    lock = entry.get("resume_lock")
    if lock is not None and lock.locked():
        try:
            lock.release()
        except RuntimeError:
            pass


# ---------------------------------------------------------------------------
# Admission control (B1): bounded active runs, FIFO queue, per-client limits.
# Defaults keep the pre-B1 behaviour: DEEPCHOICE_MAX_ACTIVE_RESEARCH=0 means no
# admission, no queue and no 429/503 from this layer.
# ---------------------------------------------------------------------------

def _event_buffer_limit() -> int:
    return _admission.settings.event_buffer_max


def _append_bounded_event(entry: dict, event: dict) -> None:
    """Append one stream event, keeping the buffer bounded.

    Terminal ``__error__`` events are never dropped; ordinary progress events are
    dropped oldest-first. The dropped count is recorded so a subscriber arriving
    after truncation is told its history is incomplete instead of being shown a
    silently shortened replay.
    """
    events = entry.setdefault("events", [])
    events.append(event)
    limit = _event_buffer_limit()
    if len(events) <= limit:
        return
    terminal = [item for item in events if "__error__" in item]
    ordinary_budget = max(0, limit - len(terminal))
    kept: list[dict] = []
    kept_ordinary = 0
    dropped = 0
    for item in reversed(events):
        if "__error__" in item:
            kept.append(item)
        elif kept_ordinary < ordinary_budget:
            kept.append(item)
            kept_ordinary += 1
        else:
            dropped += 1
    kept.reverse()
    events[:] = kept
    entry["events_dropped_total"] = entry.get("events_dropped_total", 0) + dropped


def _wake(entry: dict, sentinel=None) -> None:
    """Wake every stream subscriber without letting its wake queue grow unbounded.

    Each /stream subscription owns one bounded queue; broadcasting to all of them
    is what makes a terminal state observable by more than one concurrent
    subscriber. A full queue means that subscriber is behind: an ordinary tick may
    be coalesced (the queue already holds ticks), but a terminal sentinel is never
    dropped — that subscriber's stale ticks are drained first so it is guaranteed
    to wake once more and observe the terminal status (the data itself is already
    in entry["events"]). No subscribers means no queues and no accumulation.
    """
    subscribers = entry.get("subscribers")
    if not subscribers:
        return
    sentinel = _STREAM_TICK if sentinel is None else sentinel
    terminal = sentinel is not _STREAM_TICK
    for queue in list(subscribers):
        try:
            queue.put_nowait(sentinel)
            continue
        except asyncio.QueueFull:
            pass
        if not terminal:
            # The queue is already saturated with ticks; a fresh tick adds nothing.
            continue
        while True:
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                break
        try:
            queue.put_nowait(sentinel)
        except asyncio.QueueFull:
            pass


def _emit(entry: dict, event: dict) -> None:
    """Publish one stream event and wake every subscriber."""
    _append_bounded_event(entry, event)
    _wake(entry)


def _new_task_entry(task_id: str, client: str, *, status: str = "running",
                    task: dict | None = None, resumed: bool = False,
                    resume_attempt: int = 1) -> dict:
    return {
        "thread_id": task_id,
        "orchestrator": None,
        "subscribers": set(),
        "events": [],
        "status": status,
        "cancel_requested": False,
        "client": client,
        "task_body": task or {},
        "resumed": resumed,
        "resume_attempt": resume_attempt,
        "queued_at": time.monotonic(),
        "started_at": None,
    }


def _admission_rejection(exc: AdmissionRejected) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status,
        content={"detail": exc.detail},
        headers={"Retry-After": str(exc.retry_after)},
    )


def _fail_queued(task_id: str, code: str) -> None:
    """Terminal failure for a run that never got a slot (timeout/draining)."""
    entry = _active_tasks.get(task_id)
    if entry is None or entry.get("status") != "queued":
        return
    entry["status"] = "failed"
    entry["queue_error"] = code
    entry["error"] = code
    _emit(entry, {"__error__": {"detail": code}})
    _wake(entry, _STREAM_ERROR)
    lock = entry.get("resume_lock")
    if lock is not None and lock.locked():
        try:
            lock.release()
        except RuntimeError:
            pass
    print_agent_output(f"queued research {task_id} failed: {code}", agent="SERVER")


def _begin_draining() -> None:
    """Stop accepting work; every queued run gets an explicit terminal failure."""
    _admission.begin_draining()


def _start_admitted(run) -> None:
    """Dispatcher: turn one admitted queued run into a real background task."""
    entry = _active_tasks.get(run.task_id)
    if entry is None:
        entry = _new_task_entry(
            run.task_id, run.client, task=run.task, resumed=run.resumed,
            resume_attempt=run.resume_attempt)
        _active_tasks[run.task_id] = entry
    entry["status"] = "resuming" if run.resumed else "running"
    entry["started_at"] = time.monotonic()
    _wake(entry)
    entry["task"] = asyncio.create_task(_run_admitted(run))


async def _run_admitted(run) -> None:
    """Create the expensive resources only when a queued run is dispatched."""
    task_id = run.task_id
    entry = _active_tasks.get(task_id)
    started = False
    try:
        checkpointer = await _get_sqlite_saver()
        orchestrator = ChiefEditorAgent(run.task, checkpointer=checkpointer,
                                        thread_id=task_id)
        if entry is not None:
            entry["orchestrator"] = orchestrator
        started = True
        await _run_research(task_id, orchestrator, resume=run.resumed)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        if entry is not None:
            entry["status"] = "failed"
            entry["error"] = str(exc)
            _emit(entry, {"__error__": {"detail": str(exc)}})
            _wake(entry, _STREAM_ERROR)
        # Dispatch succeeded (a background task was created), so this terminal
        # failure belongs in runs_total even though _run_research never ran.
        _record_failed_run(entry)
        print_agent_output(f"admitted research {task_id} failed to start: {exc}",
                           agent="SERVER")
    finally:
        if not started:
            _admission.release(task_id)


_admission = AdmissionController(
    AdmissionSettings.from_env(),
    dispatcher=_start_admitted,
    on_fail=_fail_queued,
)


async def _run_research(task_id: str, orchestrator: ChiefEditorAgent,
                        resume: bool = False):
    entry = _active_tasks[task_id]
    run_started = time.monotonic()
    resume_attempt = max(1, int(entry.get("resume_attempt") or 1))

    # The run record starts from here — the moment research actually begins —
    # not from service start, and before the first node can block. The launcher's
    # guard takes its deadline from this record, so if it cannot be established
    # the task fails here: no node runs and no research outbound call is made.
    # A resumed attempt writes its own record: new attempt number, own budget.
    import run_limits

    try:
        run_limits.begin_run(task_id, str(OUTPUT_DIR / task_id),
                             attempt=resume_attempt)
    except Exception as record_err:
        await _fail_before_dispatch(task_id, entry, str(record_err))
        return

    end_state = "failed"
    try:
        stream = (orchestrator.resume_research_task() if resume
                  else orchestrator.astream_research_task())
        async for event in stream:
            _emit(entry, event)

        state = await orchestrator.get_state()
        result = state.values if state else {}
        save_snapshot(task_id, result)
        if result.get("report"):
            save_report(task_id, result["report"])

        entry["status"] = "complete"
        entry["result"] = result
        _wake(entry, _STREAM_DONE)
        end_state = "complete"
    except asyncio.CancelledError:
        # Normal cancellation (HTTP cancel or stream timer). Recorded as
        # cancelled — never as complete, and never as a forced stop. The partial
        # snapshot keeps the checkpoint position so the task can be resumed later.
        try:
            state = await orchestrator.get_state()
            partial = dict(state.values) if state and state.values else {}
            partial["_resume"] = build_resume_metadata(state, resume_attempt)
            save_failed_snapshot(task_id, partial, "research cancelled",
                                 attempt=resume_attempt, status="cancelled")
            entry["resume"] = partial["_resume"]
        except Exception as persist_err:
            print_agent_output(
                f"Failed to persist cancelled snapshot for {task_id}: {persist_err}",
                agent="SERVER")
        entry["status"] = "cancelled"
        _emit(entry, {"__error__": {"detail": "research cancelled"}})
        _wake(entry, _STREAM_ERROR)
        end_state = "cancelled"
        raise
    except Exception as e:
        # I1 fix: persist whatever the checkpoint holds so a failed run is
        # inspectable after restart instead of vanishing with process memory.
        # The checkpoint position is saved with it so a later resume knows where
        # to continue without opening the checkpoint database.
        try:
            state = await orchestrator.get_state()
            partial = dict(state.values) if state and state.values else {}
            partial["_resume"] = build_resume_metadata(state, resume_attempt)
            save_failed_snapshot(task_id, partial, str(e),
                                 attempt=resume_attempt, status="failed")
            entry["resume"] = partial["_resume"]
        except Exception as persist_err:
            print_agent_output(f"Failed to persist failure snapshot for {task_id}: {persist_err}", agent="SERVER")
        entry["status"] = "failed"
        entry["error"] = str(e)
        _emit(entry, {"__error__": {"detail": str(e)}})
        _wake(entry, _STREAM_ERROR)
        end_state = "failed"
    finally:
        # I6 fix: the per-request sqlite connection must not outlive the task.
        checkpointer = getattr(orchestrator, "checkpointer", None)
        conn = getattr(checkpointer, "conn", None)
        if conn is not None:
            try:
                await conn.close()
            except Exception:
                pass
        # A resumed attempt owns its lock until it ends, whatever the outcome.
        lock = entry.get("resume_lock")
        if lock is not None and lock.locked():
            try:
                lock.release()
            except RuntimeError:
                pass
        # Save the request counters when this research ends, whatever the
        # outcome, instead of waiting for the whole service to stop. This
        # persists the counters that already exist; it adds no new accounting.
        try:
            import run_limits

            # Record how the run ended before the counters, so an abnormal exit
            # can never be read as a completion.
            run_limits.end_run(end_state)
            run_limits.persist_counts(str(OUTPUT_DIR / task_id))
        except Exception as persist_counts_err:
            print_agent_output(
                f"Could not persist run counters for {task_id}: {persist_counts_err}",
                agent="SERVER",
            )
        # Release the admission slot exactly here, whatever ended the run
        # (complete/cancelled/failed). If the run was never admitted this is a
        # no-op, so the same finally block serves the disabled path.
        _admission.release(task_id)
        # Run accounting for /metrics: the terminal state is already decided above,
        # so this counter cannot disagree with the task status. This path covers
        # runs that entered _run_research; dispatched runs that failed before it are
        # counted by _record_failed_run, and pre-dispatch queue rejections/timeouts
        # are counted only by /admission (never in runs_total).
        _METRICS.record_run(time.monotonic() - run_started, end_state)


@app.get("/research/{task_id}/stream")
async def stream_research(task_id: str):
    entry = _active_tasks.get(task_id)
    if not entry:
        raise HTTPException(status_code=404, detail="Task not found")

    async def event_generator():
        # Each subscription gets its own bounded wake queue so that a terminal
        # wake-up reaches *every* concurrent subscriber, not just one. Data still
        # comes from the shared entry["events"] buffer; the queue only wakes us.
        wake_queue: asyncio.Queue = asyncio.Queue(maxsize=_STREAM_QUEUE_MAX)
        subscribers = entry.setdefault("subscribers", set())
        subscribers.add(wake_queue)
        try:
            # The queue position is only meaningful at subscription time: emit the
            # live snapshot instead of replaying the position captured at POST.
            if entry.get("status") == "queued":
                position = _admission.queue_position(task_id)
                if position is not None:
                    yield _format_event({"__queued__": {
                        "queue_position": position,
                        "queue_wait_s": _admission.queued_seconds(task_id),
                        "queue_timeout_s": _admission.settings.queue_timeout_s,
                        "resume": bool(entry.get("resumed")),
                    }})
            idx = 0
            dropped_seen = entry.get("events_dropped_total", 0)
            truncated_announced = False
            while True:
                dropped = entry.get("events_dropped_total", 0)
                if dropped != dropped_seen:
                    # Events this subscriber had not yet replayed were trimmed to
                    # keep the buffer bounded; keep the cursor on the same relative
                    # position instead of skipping the surviving events.
                    idx = max(0, idx - (dropped - dropped_seen))
                    dropped_seen = dropped
                if dropped and not truncated_announced:
                    truncated_announced = True
                    yield _format_event({"__history_truncated__": {"dropped": dropped}})
                events = entry["events"]
                if idx < len(events):
                    yield _format_event(events[idx])
                    idx += 1
                    continue
                status = entry.get("status")
                if status not in ("queued", "running", "resuming"):
                    break
                await wake_queue.get()
        finally:
            subscribers.discard(wake_queue)

        if entry.get("status") == "complete":
            yield f"event: __done__\ndata: {json.dumps({'node': '__done__', 'update': {}})}\n\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@app.get("/research/{task_id}/status")
async def research_status(task_id: str):
    entry = _active_tasks.get(task_id)
    if entry and entry.get("status") == "complete":
        return {
            "task_id": task_id,
            "status": "complete",
            "confidence": entry.get("result", {}).get("confidence", ""),
            "resumable": False,
            "reason": "already_complete",
        }
    if entry and entry.get("status") == "failed":
        payload = _partial_status_payload(task_id, entry.get("error"))
        if entry.get("queue_error"):
            # A queued run that never executed: report the machine-readable code
            # and make the retryability explicit (it never consumed a slot).
            payload["error"] = entry["queue_error"]
            payload["retryable"] = True
        return payload
    if entry and entry.get("status") == "cancelled":
        payload = _partial_status_payload(task_id, entry.get("error"))
        if entry.get("error") == "cancelled_while_queued":
            # No attempt snapshot exists for a run cancelled while queued; the
            # in-memory terminal state is the authoritative status.
            payload["status"] = "cancelled"
            payload["error"] = entry.get("error")
        return payload
    if entry and entry.get("status") == "queued":
        return {
            "task_id": task_id,
            "status": "queued",
            "queue_position": _admission.queue_position(task_id),
            "queue_wait_s": _admission.queued_seconds(task_id),
            "queue_timeout_s": _admission.settings.queue_timeout_s,
        }
    if entry and entry.get("status") == "resuming":
        orchestrator = entry.get("orchestrator")
        return {
            "task_id": task_id,
            "status": "resuming",
            "attempt": entry.get("resume_attempt"),
            "phase": getattr(orchestrator, "live_phase", None) or "starting",
        }

    orchestrator = entry.get("orchestrator") if entry else None
    if orchestrator:
        try:
            if orchestrator.live_phase:
                return {
                    "task_id": task_id,
                    "status": "running",
                    "phase": orchestrator.live_phase,
                }
            state = await orchestrator.get_state()
            if state and state.values:
                current = state.values.get("current_phase", "running")
                return {
                    "task_id": task_id,
                    "status": "running",
                    "phase": current,
                    "checkpoint_step": state.metadata.get("step", -1) if state.metadata else -1,
                }
        except Exception as e:
            print_agent_output(f"Status check failed for {task_id}: {e}", agent="SERVER")

    if not entry:
        snapshot = load_snapshot(task_id)
        if snapshot:
            return {
                "task_id": task_id,
                "status": "complete",
                "resumable": False,
                "reason": "already_complete",
            }
        failed = load_failed_snapshot(task_id)
        if failed:
            # A failed/cancelled run stays inspectable after a restart instead of
            # reading as "task not found"; the latest attempt snapshot carries
            # what ended it and whether the checkpoint has pending nodes.
            return _partial_status_payload(task_id, failed.get("_error"))
        # A run whose process died before it could persist a partial snapshot has
        # only its run record. Report it instead of "not found"; startup recovery
        # (when enabled) turns it into an inspectable/resumable attempt.
        run_state = _task_run_state(task_id)
        if not run_state:
            raise HTTPException(status_code=404, detail="Task not found")
        info = _resume_info(task_id)
        recorded_state = str(run_state.get("state") or "unknown")
        return {
            "task_id": task_id,
            "status": "interrupted" if recorded_state == "running" else recorded_state,
            "error": str(run_state.get("detail") or ""),
            "attempt": info["attempt"],
            "max_attempts": info["max_attempts"],
            "resumable": info["resumable"],
            "reason": info["reason"],
            "next_node": info["next_node"],
            "checkpoint_step": info["checkpoint_step"],
        }

    return {
        "task_id": task_id,
        "status": "running",
        "phase": "unknown",
    }


@app.post("/research/{task_id}/resume")
async def resume_research(task_id: str, request: Request, body: dict | None = None):
    """Continue a failed task from its latest checkpoint.

    Disabled by default (RESUME_ENABLED=0). Every refusal is explicit: the caller
    learns whether the task is complete, exhausted, written by another graph
    schema, or simply has no pending checkpoint nodes. When admission is enabled
    a resume goes through the same boundary as a new run: a queued resume creates
    its orchestrator/checkpointer only when it is actually dispatched.
    """
    if not resume_enabled():
        raise HTTPException(
            status_code=404,
            detail="RESUME_DISABLED: resume is disabled (RESUME_ENABLED=0)",
        )
    if not body or body.get("confirm") is not True:
        raise HTTPException(
            status_code=400,
            detail='RESUME_CONFIRM_REQUIRED: pass {"confirm": true}',
        )

    complete = load_snapshot(task_id)
    failed = load_failed_snapshot(task_id)
    run_state = _task_run_state(task_id)
    if not complete and not failed and not run_state:
        raise HTTPException(status_code=404, detail="Task not found")

    info = build_resume_info(
        complete_snapshot=complete,
        failed_snapshot=failed,
        run_state=run_state,
        current_schema_version=_current_schema_version(),
    )
    if not info["resumable"]:
        code, status_code = _RESUME_REASON_ERRORS.get(
            info["reason"], ("NOT_RESUMABLE", 409))
        raise HTTPException(
            status_code=status_code,
            detail=f"{code}: {info['reason']}",
        )

    entry = _active_tasks.get(task_id)
    if entry and entry.get("status") in {"running", "resuming", "queued"}:
        raise HTTPException(
            status_code=409,
            detail="RESUME_IN_PROGRESS: task is already running",
        )
    lock = _resume_locks.setdefault(task_id, asyncio.Lock())
    if lock.locked():
        raise HTTPException(
            status_code=409,
            detail="RESUME_IN_PROGRESS: a resume is already in progress",
        )
    await lock.acquire()

    client = client_identity(request)
    spawned = False
    queued_admission = False
    admitted_started = False
    checkpointer = None
    try:
        checkpointer = await _get_sqlite_saver()
        if checkpointer is None:
            raise HTTPException(
                status_code=409,
                detail="NOT_RESUMABLE: checkpoint store unavailable",
            )
        task = (failed or {}).get("task") or {}
        # Confirm the checkpoint really has pending nodes before starting: the
        # saved metadata can be stale if the database was pruned.
        probe = ChiefEditorAgent(task, checkpointer=checkpointer,
                                 thread_id=task_id)
        state = await probe.get_state()
        next_nodes = list(getattr(state, "next", None) or ())
        if not next_nodes:
            raise HTTPException(
                status_code=409,
                detail="NOT_RESUMABLE: no pending checkpoint nodes",
            )

        attempt = int(info["attempt"]) + 1
        try:
            admitted = _admission.submit(
                task_id, task, client, resumed=True, resume_attempt=attempt)
        except AdmissionRejected as exc:
            return _admission_rejection(exc)

        if admitted["status"] == "queued":
            queued_entry = _new_task_entry(
                task_id, client, status="queued", task=task, resumed=True,
                resume_attempt=attempt)
            queued_entry["resume_lock"] = lock
            _active_tasks[task_id] = queued_entry
            # /stream emits the live queue snapshot when the subscriber attaches.
            queued_admission = True
            print_agent_output(
                f"Resume of {task_id} queued (attempt {attempt}/"
                f"{info['max_attempts']})", agent="SERVER")
            return JSONResponse(status_code=202, content={
                "task_id": task_id,
                "status": "queued",
                "queue_position": admitted["queue_position"],
                "attempt": attempt,
                "max_attempts": info["max_attempts"],
                "next_nodes": next_nodes,
                "next_node": next_nodes[0],
                "checkpoint_step": info["checkpoint_step"],
            })

        admitted_started = True
        orchestrator = ChiefEditorAgent(task, checkpointer=checkpointer,
                                        thread_id=task_id)
        resumed_entry = _new_task_entry(
            task_id, client, status="resuming", task=task, resumed=True,
            resume_attempt=attempt)
        resumed_entry["orchestrator"] = orchestrator
        resumed_entry["resume_lock"] = lock
        _active_tasks[task_id] = resumed_entry
        resumed_entry["task"] = asyncio.create_task(
            _run_research(task_id, orchestrator, resume=True))
        spawned = True
        print_agent_output(
            f"Resuming {task_id} from checkpoint (attempt {attempt}/"
            f"{info['max_attempts']})", agent="SERVER")
        return JSONResponse(status_code=202, content={
            "task_id": task_id,
            "status": "resuming",
            "attempt": attempt,
            "max_attempts": info["max_attempts"],
            "next_nodes": next_nodes,
            "next_node": next_nodes[0],
            "checkpoint_step": info["checkpoint_step"],
        })
    finally:
        if not spawned:
            if admitted_started and not queued_admission:
                # The slot was admitted before the run was actually spawned; a
                # failure here must release it instead of leaking capacity.
                _admission.release(task_id)
            if checkpointer is not None:
                conn = getattr(checkpointer, "conn", None)
                if conn is not None:
                    try:
                        await conn.close()
                    except Exception:
                        pass
            # A queued resume keeps its lock while it waits, so a second resume
            # request cannot start a competing attempt; the lock is released by
            # _run_research or by the queue failure path.
            if not queued_admission and lock.locked():
                try:
                    lock.release()
                except RuntimeError:
                    pass


@app.get("/research/{task_id}/checkpoints")
async def research_checkpoints(task_id: str):
    entry = _active_tasks.get(task_id)
    if not entry:
        raise HTTPException(status_code=404, detail="Task not found")

    orchestrator = entry.get("orchestrator")
    if not orchestrator:
        raise HTTPException(status_code=404, detail="Orchestrator not found")

    try:
        history = await orchestrator.get_state_history()
        checkpoints = []
        for state in history:
            cp = {
                "step": state.metadata.get("step", "?") if state.metadata else "?",
                "source": state.metadata.get("source", "?") if state.metadata else "?",
                "phase": state.values.get("current_phase", "") if state.values else "",
                "confidence": state.values.get("confidence", "") if state.values else "",
            }
            checkpoints.append(cp)
        return {"task_id": task_id, "checkpoints": checkpoints}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/research/{task_id}/report")
async def research_report(task_id: str, format: str = ""):
    snapshot = load_snapshot(task_id)
    if not snapshot:
        raise HTTPException(status_code=404, detail="Task not found")

    requested_format = format or snapshot.get("task", {}).get("report_format", "what_why_how")
    renderer = FORMAT_RENDERERS.get(requested_format, render_what_why_how)
    report = renderer(snapshot)

    return {"task_id": task_id, "report": report, "format": requested_format}


@app.get("/research/{task_id}/annotated")
async def research_annotated(task_id: str, format: str = ""):
    """Report with numbered citation badges and TOC anchors for the reading view."""
    snapshot = load_snapshot(task_id)
    if not snapshot:
        raise HTTPException(status_code=404, detail="Task not found")

    requested_format = format or snapshot.get("task", {}).get("report_format", "what_why_how")
    renderer = FORMAT_RENDERERS.get(requested_format, render_what_why_how)
    report = renderer(snapshot)

    registry = number_sources(snapshot.get("evidence_chains", []))
    report = inject_citations(report, registry)
    toc, report = build_toc(report)

    return {
        "task_id": task_id,
        "format": requested_format,
        "report": report,
        "toc": toc,
        "citations": registry,
    }


@app.get("/research/{task_id}/export")
async def research_export(task_id: str, format: str = "md", report_format: str = ""):
    snapshot = load_snapshot(task_id)
    if not snapshot:
        raise HTTPException(status_code=404, detail="Task not found")

    renderer = FORMAT_RENDERERS.get(
        report_format or snapshot.get("task", {}).get("report_format", "what_why_how"),
        render_what_why_how,
    )
    report = renderer(snapshot)

    filename = f"deepchoice-report-{task_id}"
    export_format = format or "md"

    if export_format == "md":
        return Response(
            content=report,
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}.md"'},
        )

    if export_format == "pdf":
        registry = number_sources(snapshot.get("evidence_chains", []))
        report = inject_citations(report, registry)
        _, report = build_toc(report)
        try:
            pdf_bytes = render_pdf(report)
        except ImportError:
            raise HTTPException(
                status_code=501,
                detail="PDF support not installed (xhtml2pdf). Use format=md or browser print.",
            )
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="{filename}.pdf"'},
        )

    raise HTTPException(status_code=400, detail=f"Unsupported format: {export_format}")


@app.get("/research/{task_id}/snapshot")
async def research_snapshot(task_id: str, attempt: int | None = None):
    if attempt is not None:
        if attempt < 1:
            raise HTTPException(status_code=422,
                                detail="attempt must be a positive integer")
        # Explicit attempt inspection: any persisted partial attempt can be read
        # by number, even after the task was later completed by another attempt.
        partial = load_failed_snapshot(task_id, attempt=attempt)
        if not partial:
            raise HTTPException(status_code=404, detail="Attempt not found")
        return partial
    snapshot = load_snapshot(task_id)
    if not snapshot:
        # A failed/cancelled run persists a partial snapshot per attempt. The
        # latest one is served here (marked `_status` and carrying `_error`) so
        # the partial result is inspectable rather than answering 404.
        snapshot = load_failed_snapshot(task_id)
    if not snapshot:
        raise HTTPException(status_code=404, detail="Task not found")
    return snapshot


@app.post("/research/{task_id}/regenerate")
async def regenerate_report(task_id: str, format: str = "what_why_how"):
    snapshot = load_snapshot(task_id)
    if not snapshot:
        raise HTTPException(status_code=404, detail="Task not found")

    renderer = FORMAT_RENDERERS.get(format, render_what_why_how)
    report = renderer(snapshot)
    save_report(task_id, report)
    return {"task_id": task_id, "report": report, "format": format}


@app.get("/tasks/{task_id}")
async def task_status(task_id: str):
    """Convenience alias for /research/{task_id}/status."""
    return await research_status(task_id)


@app.get("/history")
async def history():
    return {"tasks": list_history()}
