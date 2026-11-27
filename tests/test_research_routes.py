"""Tests for the research progress SSE stream and /status endpoints.

Follows the TestClient + module-level _active_tasks injection pattern from
tests/clarify/test_clarify_routes.py (injection into the shared app module's
dict, which is the right fit here — no app rebuild needed).

Post-S-fix semantics (2026-08-27): the background task (_run_research) is the
single execution of the pipeline; it appends events to entry["events"] and
wakes stream subscribers through one bounded wake queue per subscription. The
stream endpoint only replays entry["events"] and never executes the pipeline
itself. Multiple concurrent subscribers of the same task each get their own
wake-up, so a terminal state cannot strand one of them (B1 follow-up fix).
"""
import asyncio
import json
import sys

import httpx
import pytest
import pytest_asyncio
from fastapi.testclient import TestClient

import deepchoice.server.app as app_module
from deepchoice.server.admission import AdmissionController, AdmissionSettings

client = TestClient(app_module.app)

TASK_ID = "fake_task_1"

# node -> phase pairs matching NODE_TO_PHASE in src/deepchoice/server/app.py
EXPECTED_EVENTS = [
    ("query_analyzer", "query_analysis"),
    ("query_adapter", "query_analysis"),
    ("multi_retriever", "retrieval"),
    ("source_evaluator", "source_evaluation"),
    ("conflict_detector", "conflict_detection"),
    ("evidence_chain", "evidence_chain"),
    ("conclusion_synthesizer", "evidence_chain"),
    ("report_generator", "report_generation"),
    ("self_reviewer", "self_review"),
]

NODE_EVENTS = [
    {"query_analyzer": {"sub_questions": ["q1"]}},
    {"query_adapter": {"adapted_queries": {}}},
    {"multi_retriever": {"search_results": []}},
    {"source_evaluator": {"source_scores": []}},
    {"conflict_detector": {"conflicts": []}},
    {"evidence_chain": {"evidence_chains": []}},
    {"conclusion_synthesizer": {"final_recommendation": {}}},
    {"report_generator": {"report": "# R"}},
    {"self_reviewer": {"confidence": "high"}},
]


class FakeState:
    def __init__(self, values=None, metadata=None):
        self.values = values or {}
        self.metadata = metadata


class FakeOrchestrator:
    """Minimal stand-in for ChiefEditorAgent, streamed from app_module._active_tasks."""

    def __init__(self, events=None, exc=None, live_phase=None, state=None, checkpointer=None):
        self.thread_id = "fake-thread"
        self.events = events or []
        self.exc = exc
        self.live_phase = live_phase
        self.state = state
        self.checkpointer = checkpointer
        self.astream_calls = 0

    async def astream_research_task(self):
        self.astream_calls += 1
        if self.exc is not None:
            raise self.exc
        for event in self.events:
            yield event

    async def get_state(self):
        if self.state is not None:
            return self.state
        raise RuntimeError("get_state should not be reached when live_phase is set")


def _register(orchestrator, *, status="running", events=None):
    app_module._active_tasks[TASK_ID] = {
        "thread_id": orchestrator.thread_id,
        "orchestrator": orchestrator,
        "subscribers": set(),
        "events": list(events or []),
        "status": status,
    }


def _parse_stream(text):
    return [json.loads(line[5:]) for line in text.splitlines() if line.startswith("data:")]


class TestStreamEventFormat:
    def test_stream_events_carry_node_phase_ts_update(self):
        _register(FakeOrchestrator(), status="complete", events=NODE_EVENTS)

        resp = client.get(f"/research/{TASK_ID}/stream")
        assert resp.status_code == 200
        events = _parse_stream(resp.text)

        assert len(events) == len(EXPECTED_EVENTS) + 1  # node events + __done__
        for event, (node, phase) in zip(events, EXPECTED_EVENTS):
            assert event["node"] == node
            assert event["phase"] == phase
            assert "update" in event
            assert isinstance(event["ts"], float)

        assert events[-1] == {"node": "__done__", "update": {}}

    def test_stream_error_event_and_no_done_after_error(self):
        _register(FakeOrchestrator(), status="failed",
                  events=[{"__error__": {"detail": "boom"}}])

        resp = client.get(f"/research/{TASK_ID}/stream")
        assert resp.status_code == 200
        events = _parse_stream(resp.text)

        assert len(events) == 1
        assert events[0]["node"] == "__error__"
        assert "boom" in events[0]["detail"]
        assert all(e["node"] != "__done__" for e in events)

    def test_stream_replays_only_events_never_executes(self):
        orch = FakeOrchestrator(events=NODE_EVENTS)
        _register(orch, status="complete", events=NODE_EVENTS)

        client.get(f"/research/{TASK_ID}/stream")

        assert orch.astream_calls == 0


class TestBackgroundRun:
    def test_run_streams_once_and_saves_snapshot(self, monkeypatch):
        saved = {}
        monkeypatch.setattr(app_module, "save_snapshot",
                            lambda task_id, state: saved.setdefault("snapshot", state) or None)
        monkeypatch.setattr(app_module, "save_report",
                            lambda task_id, report: saved.setdefault("report", report) or None)

        orch = FakeOrchestrator(events=NODE_EVENTS,
                                state=FakeState(values={"report": "# R", "confidence": "high"}))
        _register(orch)

        asyncio.run(app_module._run_research(TASK_ID, orch))

        assert orch.astream_calls == 1  # single execution — B1 fix
        entry = app_module._active_tasks[TASK_ID]
        assert entry["status"] == "complete"
        assert len(entry["events"]) == len(NODE_EVENTS)
        assert saved["snapshot"]["confidence"] == "high"
        assert saved["report"] == "# R"

    def test_run_failure_saves_partial_and_records_error(self, monkeypatch):
        saved = {}
        monkeypatch.setattr(
            app_module, "save_failed_snapshot",
            lambda task_id, state, error, attempt=1, status="failed":
                saved.setdefault("partial", (state, error, attempt, status)) or None)

        orch = FakeOrchestrator(
            events=NODE_EVENTS[:2], exc=RuntimeError("boom"),
            state=FakeState(values={"task": {"query": "x"}}),
        )
        _register(orch)

        asyncio.run(app_module._run_research(TASK_ID, orch))

        entry = app_module._active_tasks[TASK_ID]
        assert entry["status"] == "failed"
        assert entry["error"] == "boom"
        assert entry["events"][-1] == {"__error__": {"detail": "boom"}}
        partial_state, error, attempt, status = saved["partial"]
        assert partial_state["task"] == {"query": "x"}
        # The attempt number and the status are persisted with the partial state
        # so the attempt can be inspected and resumed later.
        assert attempt == 1
        assert status == "failed"
        assert partial_state["_resume"]["attempt"] == 1
        assert error == "boom"

    def test_run_closes_checkpointer_connection(self, monkeypatch):
        closed = []

        class FakeConn:
            async def close(self):
                closed.append(True)

        checkpointer = type("FakeCP", (), {"conn": FakeConn()})()
        orch = FakeOrchestrator(events=NODE_EVENTS,
                                state=FakeState(values={"report": "# R"}), checkpointer=checkpointer)
        _register(orch)
        monkeypatch.setattr(app_module, "save_snapshot", lambda *a, **k: None)
        monkeypatch.setattr(app_module, "save_report", lambda *a, **k: None)

        asyncio.run(app_module._run_research(TASK_ID, orch))

        assert closed == [True]


class TestStatusLivePhase:
    def test_status_prefers_orchestrator_live_phase(self):
        _register(FakeOrchestrator(live_phase="multi_retriever"))

        resp = client.get(f"/research/{TASK_ID}/status")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "running"
        assert data["phase"] == "multi_retriever"


# ---------------------------------------------------------------------------
# Admission routes (B1): bounded active runs, queue, per-client limits.
# The pipeline itself is replaced by a fake runner so these tests are purely
# about the admission boundary (no SQLite checkpoint, no model call).
# ---------------------------------------------------------------------------

_FAKE = {"seconds": 0.25}


async def _fake_run(task_id, orchestrator=None, resume=False):
    try:
        await asyncio.sleep(_FAKE["seconds"])
        entry = app_module._active_tasks.get(task_id)
        if entry is not None and entry.get("status") not in {"cancelled", "failed"}:
            entry["status"] = "complete"
            entry["result"] = {}
            app_module._wake(entry, app_module._STREAM_DONE)
    finally:
        app_module._admission.release(task_id)


async def _no_saver():
    return None


@pytest_asyncio.fixture
async def admission(monkeypatch):
    """Install a configurable admission controller + fake runner on the app."""
    monkeypatch.setattr(app_module, "_get_sqlite_saver", _no_saver)
    monkeypatch.setattr(app_module, "_run_research", _fake_run)
    monkeypatch.setattr(sys.modules[__name__], "_FAKE", {"seconds": 0.25})

    created = []

    def make(**overrides):
        base = dict(max_active=1, max_queued=1, max_active_per_client=10,
                    max_pending_per_client=10, queue_timeout_s=600.0,
                    event_buffer_max=1000)
        base.update(overrides)
        controller = AdmissionController(
            AdmissionSettings(**base),
            dispatcher=app_module._start_admitted,
            on_fail=app_module._fail_queued)
        monkeypatch.setattr(app_module, "_admission", controller)
        created.append(controller)
        return controller

    app_module._active_tasks.clear()
    yield make
    # The fake runners are still sleeping on this test's loop; cancel and await
    # them so the closed loop does not report pending tasks at teardown. Repeat:
    # cancelling one admitted run can dispatch the next queued one.
    for _ in range(3):
        pending = [entry.get("task") for entry in app_module._active_tasks.values()]
        pending = [task for task in pending if task is not None and not task.done()]
        if not pending:
            break
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    for controller in created:
        controller.reset_for_tests()
    app_module._active_tasks.clear()


def _asgi_client() -> "httpx.AsyncClient":
    """An ASGI client that does not cancel tasks when a request returns.

    The module-level TestClient runs each request through a blocking portal that
    cancels background asyncio tasks spawned by an endpoint when the request
    completes. These admission tests need those tasks to keep running (they are
    the admitted research runs), so they drive the same ASGI app through httpx
    inside the test's own event loop.
    """
    transport = httpx.ASGITransport(app=app_module.app)
    return httpx.AsyncClient(transport=transport, base_url="http://testserver")


async def _post_research(http, client_key="client-1"):
    return await http.post(
        "/research",
        json={"query": "LangGraph vs CrewAI", "scene_context": "solo"},
        headers={"x-api-key": client_key},
    )


class TestAdmissionRoutes:
    @pytest.mark.asyncio
    async def test_global_cap_queue_and_queue_full(self, admission):
        controller = admission(max_active=1, max_queued=1)
        async with _asgi_client() as http:
            started = await _post_research(http, "c1")
            assert started.status_code == 200
            assert started.json()["status"] == "started"

            queued = await _post_research(http, "c2")
            assert queued.status_code == 200
            assert queued.json()["status"] == "queued"
            assert queued.json()["queue_position"] == 1

            full = await _post_research(http, "c3")
            assert full.status_code == 503
            assert full.json()["detail"] == "queue_full"
            assert full.headers.get("Retry-After")
        assert controller.snapshot()["active"] == 1
        assert controller.snapshot()["queued"] == 1

    @pytest.mark.asyncio
    async def test_per_client_concurrency_429(self, admission):
        admission(max_active=2, max_queued=2,
                  max_active_per_client=1, max_pending_per_client=2)
        async with _asgi_client() as http:
            first = await _post_research(http, "same-key")
            assert first.json()["status"] == "started"
            rejected = await _post_research(http, "same-key")
            assert rejected.status_code == 429
            assert rejected.json()["detail"] == "client_concurrency"
            assert rejected.headers.get("Retry-After")
            # A different client still gets in.
            other = await _post_research(http, "other-key")
            assert other.json()["status"] == "started"

    @pytest.mark.asyncio
    async def test_per_client_pending_429(self, admission):
        admission(max_active=1, max_queued=4,
                  max_active_per_client=1, max_pending_per_client=2)
        async with _asgi_client() as http:
            # Another client holds the only running slot, so this client's
            # requests are queued (pending = running + queued).
            holder = await _post_research(http, "holder-key")
            assert holder.json()["status"] == "started"
            first = await _post_research(http, "same-key")
            assert first.json()["status"] == "queued"
            second = await _post_research(http, "same-key")
            assert second.json()["status"] == "queued"
            rejected = await _post_research(http, "same-key")
            assert rejected.status_code == 429
            assert rejected.json()["detail"] == "client_pending"

    @pytest.mark.asyncio
    async def test_queued_status_and_stream_waits(self, admission, monkeypatch):
        monkeypatch.setattr(sys.modules[__name__], "_FAKE", {"seconds": 0.4})
        admission(max_active=1, max_queued=1)
        async with _asgi_client() as http:
            await _post_research(http, "c1")
            queued = await _post_research(http, "c2")
            task_id = queued.json()["task_id"]

            status = (await http.get(f"/research/{task_id}/status")).json()
            assert status["status"] == "queued"
            assert status["queue_position"] == 1
            assert status["queue_wait_s"] is not None
            assert status["queue_timeout_s"] == 600.0

            stream = await http.get(f"/research/{task_id}/stream")
            parsed = _parse_stream(stream.text)
            nodes = [event["node"] for event in parsed]
            assert nodes[0] == "__queued__"
            # The queued event carries the live subscription-time snapshot.
            queued_event = parsed[0]["update"]
            assert queued_event["queue_position"] == 1
            assert queued_event["queue_wait_s"] is not None
            assert "__done__" in nodes, "the queued stream must continue after start"

    @pytest.mark.asyncio
    async def test_admission_endpoint_reports_counters_and_queue(self, admission):
        controller = admission(max_active=1, max_queued=2)
        async with _asgi_client() as http:
            started = await _post_research(http, "c1")
            queued = await _post_research(http, "c2")
            payload = (await http.get("/admission")).json()

        assert payload["admission"]["active"] == 1
        assert payload["admission"]["queued"] == 1
        assert payload["admission"]["accepted"] == 2
        assert payload["active"][0]["task_id"] == started.json()["task_id"]
        assert payload["queue"][0]["task_id"] == queued.json()["task_id"]
        assert payload["queue"][0]["queue_position"] == 1
        assert payload["queue"][0]["queue_wait_s"] is not None
        # The operational endpoint must not leak the research task payload.
        assert "task_body" not in payload["queue"][0]
        assert controller.snapshot()["queued"] == 1

    @pytest.mark.asyncio
    async def test_queue_timeout_is_a_terminal_retryable_failure(self, admission):
        _FAKE["seconds"] = 2.0
        controller = admission(max_active=1, max_queued=1, queue_timeout_s=0.1)
        async with _asgi_client() as http:
            await _post_research(http, "c1")
            queued = await _post_research(http, "c2")
            task_id = queued.json()["task_id"]

            await asyncio.sleep(0.3)
            status = (await http.get(f"/research/{task_id}/status")).json()
            assert status["status"] == "failed"
            assert status["error"] == "queue_timeout"
            assert status["retryable"] is True

            stream = await http.get(f"/research/{task_id}/stream")
            events = _parse_stream(stream.text)
            assert events[-1]["node"] == "__error__"
            assert events[-1]["detail"] == "queue_timeout"
        assert controller.snapshot()["timed_out"] == 1
        assert controller.snapshot()["queued"] == 0

    @pytest.mark.asyncio
    async def test_cancel_queued_removes_it_without_consuming_a_slot(self, admission):
        _FAKE["seconds"] = 2.0
        controller = admission(max_active=1, max_queued=2)
        async with _asgi_client() as http:
            await _post_research(http, "c1")
            queued = await _post_research(http, "c2")
            task_id = queued.json()["task_id"]

            cancelled = await http.post(f"/research/{task_id}/cancel")
            assert cancelled.status_code == 200
            assert cancelled.json()["status"] == "cancelled"
            status = (await http.get(f"/research/{task_id}/status")).json()
            assert status["status"] == "cancelled"

            # The freed queue slot can be used by another client right away.
            replacement = await _post_research(http, "c3")
            assert replacement.json()["queue_position"] == 1
        assert controller.snapshot()["queued"] == 1
        assert controller.snapshot()["cancelled"] == 1

    @pytest.mark.asyncio
    async def test_draining_refuses_new_work_and_fails_queued_tasks(self, admission):
        _FAKE["seconds"] = 2.0
        controller = admission(max_active=1, max_queued=2)
        async with _asgi_client() as http:
            await _post_research(http, "c1")
            queued = await _post_research(http, "c2")
            task_id = queued.json()["task_id"]

            app_module._begin_draining()
            assert controller.snapshot()["draining"] is True
            await asyncio.sleep(0.05)
            status = (await http.get(f"/research/{task_id}/status")).json()
            assert status["status"] == "failed"
            assert status["error"] == "service_draining"

            refused = await _post_research(http, "c3")
            assert refused.status_code == 503
            assert refused.json()["detail"] == "draining"
            assert refused.headers.get("Retry-After")

    @pytest.mark.asyncio
    async def test_queued_request_does_not_open_the_checkpointer(self, admission,
                                                                monkeypatch):
        calls = []

        async def counting_saver():
            calls.append(True)
            return None

        monkeypatch.setattr(app_module, "_get_sqlite_saver", counting_saver)
        monkeypatch.setattr(sys.modules[__name__], "_FAKE", {"seconds": 2.0})
        admission(max_active=1, max_queued=1)
        async with _asgi_client() as http:
            started = await _post_research(http, "c1")
            assert started.json()["status"] == "started"
            calls.clear()

            queued = await _post_research(http, "c2")
            assert queued.json()["status"] == "queued"
            assert calls == [], "a queued run must not open the SQLite checkpointer"

    @pytest.mark.asyncio
    async def test_failed_run_releases_the_slot(self, admission, monkeypatch):
        async def failing_run(task_id, orchestrator=None, resume=False):
            try:
                await asyncio.sleep(0.05)
                entry = app_module._active_tasks.get(task_id)
                if entry is not None:
                    entry["status"] = "failed"
                    entry["error"] = "boom"
            finally:
                app_module._admission.release(task_id)

        monkeypatch.setattr(app_module, "_run_research", failing_run)
        controller = admission(max_active=1, max_queued=1)
        async with _asgi_client() as http:
            first = await _post_research(http, "c1")
            assert first.json()["status"] == "started"
            for _ in range(100):
                if controller.snapshot()["active"] == 0:
                    break
                await asyncio.sleep(0.02)
            assert controller.snapshot()["active"] == 0
            # The freed slot accepts the next run instead of leaking it.
            second = await _post_research(http, "c2")
            assert second.json()["status"] == "started"

    @pytest.mark.asyncio
    async def test_start_failure_releases_the_admission_slot(self, admission,
                                                             monkeypatch):
        controller = admission(max_active=1, max_queued=1)

        async def broken_saver():
            raise RuntimeError("checkpoint store unavailable")

        monkeypatch.setattr(app_module, "_get_sqlite_saver", broken_saver)
        async with _asgi_client() as http:
            failed = await _post_research(http, "c1")
            assert failed.status_code == 500
            assert controller.snapshot()["active"] == 0

        # The released slot accepts the next run instead of leaking capacity.
        monkeypatch.setattr(app_module, "_get_sqlite_saver", _no_saver)
        async with _asgi_client() as http:
            recovered = await _post_research(http, "c2")
            assert recovered.json()["status"] == "started"

    @pytest.mark.asyncio
    async def test_wake_queues_are_bounded_and_terminal_is_never_dropped(self, admission):
        admission(max_active=1)
        entry = app_module._new_task_entry(
            "wake-task", "client", status="running", task={})
        app_module._active_tasks["wake-task"] = entry
        # No subscriber means no wake queues exist and nothing accumulates.
        for index in range(100):
            app_module._emit(entry, {"query_analyzer": {"seq": index}})
        assert entry["subscribers"] == set()

        # A saturated subscriber queue coalesces ordinary ticks...
        queue: asyncio.Queue = asyncio.Queue(maxsize=app_module._STREAM_QUEUE_MAX)
        entry["subscribers"].add(queue)
        for _ in range(100):
            app_module._wake(entry)
        assert queue.qsize() <= app_module._STREAM_QUEUE_MAX

        # ...but a terminal sentinel drains the stale ticks and is never dropped.
        entry["status"] = "complete"
        app_module._wake(entry, app_module._STREAM_DONE)
        items = []
        while not queue.empty():
            items.append(queue.get_nowait())
        assert app_module._STREAM_DONE in items
        assert len(entry["subscribers"]) == 1

    @pytest.mark.asyncio
    async def test_event_buffer_is_bounded_and_announces_truncation(self, admission):
        admission(max_active=1, event_buffer_max=5)
        entry = app_module._new_task_entry(
            "buffer-task", "client", status="complete", task={})
        app_module._active_tasks["buffer-task"] = entry
        for index in range(10):
            app_module._emit(entry, {"query_analyzer": {"seq": index}})
        app_module._emit(entry, {"__error__": {"detail": "boom"}})

        assert len(entry["events"]) <= 5
        assert any("__error__" in item for item in entry["events"])
        assert entry["events_dropped_total"] >= 6

        async with _asgi_client() as http:
            stream = await http.get("/research/buffer-task/stream")
        events = _parse_stream(stream.text)
        assert events[0]["node"] == "__history_truncated__"
        assert any(event["node"] == "__error__" for event in events)


class TestStreamBroadcast:
    """Every /stream subscription must be woken for itself (B1 follow-up)."""

    TASK = "broadcast-task"

    @staticmethod
    def _register(entry_task_id: str = TASK, status: str = "running") -> dict:
        entry = app_module._new_task_entry(
            entry_task_id, "client", status=status, task={})
        app_module._active_tasks[entry_task_id] = entry
        return entry

    @pytest.mark.asyncio
    async def test_two_concurrent_subscribers_both_receive_done(self):
        entry = self._register()
        try:
            async with _asgi_client() as http:
                async def read_stream() -> list[dict]:
                    response = await http.get(f"/research/{self.TASK}/stream")
                    return _parse_stream(response.text)

                first = asyncio.create_task(read_stream())
                second = asyncio.create_task(read_stream())
                for _ in range(200):
                    if len(entry["subscribers"]) == 2:
                        break
                    await asyncio.sleep(0.01)
                assert len(entry["subscribers"]) == 2, (
                    "both subscriptions must register their own wake queue")

                entry["events"].append({"report_generator": {"report": "# R"}})
                entry["status"] = "complete"
                app_module._wake(entry, app_module._STREAM_DONE)

                streams = await asyncio.wait_for(
                    asyncio.gather(first, second), timeout=5)
        finally:
            app_module._active_tasks.pop(self.TASK, None)

        for events in streams:
            nodes = [event["node"] for event in events]
            assert "report_generator" in nodes
            assert nodes[-1] == "__done__"
        # Both generators unregistered on the way out.
        assert entry["subscribers"] == set()

    @pytest.mark.asyncio
    async def test_error_terminal_reaches_both_subscribers_without_done(self):
        entry = self._register()
        try:
            async with _asgi_client() as http:
                async def read_stream() -> list[dict]:
                    response = await http.get(f"/research/{self.TASK}/stream")
                    return _parse_stream(response.text)

                first = asyncio.create_task(read_stream())
                second = asyncio.create_task(read_stream())
                for _ in range(200):
                    if len(entry["subscribers"]) == 2:
                        break
                    await asyncio.sleep(0.01)
                assert len(entry["subscribers"]) == 2

                entry["status"] = "failed"
                entry["error"] = "boom"
                app_module._emit(entry, {"__error__": {"detail": "boom"}})
                app_module._wake(entry, app_module._STREAM_ERROR)

                streams = await asyncio.wait_for(
                    asyncio.gather(first, second), timeout=5)
        finally:
            app_module._active_tasks.pop(self.TASK, None)

        for events in streams:
            nodes = [event["node"] for event in events]
            assert nodes[-1] == "__error__"
            assert "__done__" not in nodes
        assert entry["subscribers"] == set()

    @pytest.mark.asyncio
    async def test_closed_stream_removes_its_subscriber(self):
        entry = self._register()
        try:
            async with _asgi_client() as http:
                request = asyncio.create_task(
                    http.get(f"/research/{self.TASK}/stream"))
                for _ in range(200):
                    if len(entry["subscribers"]) == 1:
                        break
                    await asyncio.sleep(0.01)
                assert len(entry["subscribers"]) == 1

                request.cancel()
                try:
                    await request
                except asyncio.CancelledError:
                    pass

                for _ in range(200):
                    if not entry["subscribers"]:
                        break
                    await asyncio.sleep(0.01)
                assert entry["subscribers"] == set()
        finally:
            app_module._active_tasks.pop(self.TASK, None)
