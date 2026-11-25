"""Bounded admission, FIFO queueing and per-client concurrency for research.

The server used to start a full research pipeline on every ``POST /research``:
a burst of N requests immediately created N retrieval/LLM pipelines, with no
global cap on running work, no queue, and no per-client limit. This controller
is the admission boundary in front of that work:

  * at most ``max_active`` research runs at once;
  * at most ``max_queued`` waiting runs, FIFO, with a live queue position;
  * at most ``max_active_per_client`` running and ``max_pending_per_client``
    running+queued per client (clients are identified exactly as the rate
    limiter identifies them: API-key hash, else client address);
  * a queued run that waits longer than ``queue_timeout_s`` fails with the
    ``queue_timeout`` code instead of hanging forever;
  * a bounded event buffer (``event_buffer_max``) for the progress stream, so a
    slow subscriber cannot make memory grow without bound.

Disabled by default: ``DEEPCHOICE_MAX_ACTIVE_RESEARCH=0`` keeps the historical
behaviour (every request starts immediately; no queue, no 429/503). Setting it
to a positive value enables admission; the demo/load configuration is
``MAX_ACTIVE=2, MAX_QUEUED=8, MAX_ACTIVE_PER_CLIENT=1, MAX_PENDING_PER_CLIENT=2``.

Scheduling is kept deliberately simple: ``submit`` and ``release`` mutate the
state synchronously inside the event loop (there is no await between the check
and the mutation), so no lock or condition variable is needed and the state
cannot be interleaved by another request. The dispatcher callback is invoked
synchronously when a slot frees; the application is responsible for turning that
into a background task and for creating the expensive resources (SQLite
checkpointer, orchestrator) only at that moment.
"""
from __future__ import annotations

import asyncio
import os
import time
from collections import deque
from dataclasses import dataclass, field


def _read_non_negative_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value >= 0 else default


def _read_positive_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


@dataclass(frozen=True)
class AdmissionSettings:
    """Environment-driven admission configuration (all values resolved once)."""

    max_active: int = 0
    max_queued: int = 0
    max_active_per_client: int = 1
    max_pending_per_client: int = 2
    queue_timeout_s: float = 600.0
    event_buffer_max: int = 1000

    @property
    def enabled(self) -> bool:
        """Admission is off unless a positive global active cap is configured."""
        return self.max_active > 0

    @classmethod
    def from_env(cls) -> "AdmissionSettings":
        return cls(
            max_active=_read_non_negative_int("DEEPCHOICE_MAX_ACTIVE_RESEARCH", 0),
            max_queued=_read_non_negative_int("DEEPCHOICE_MAX_QUEUED", 0),
            max_active_per_client=_read_non_negative_int(
                "DEEPCHOICE_MAX_ACTIVE_PER_CLIENT", 1),
            max_pending_per_client=_read_non_negative_int(
                "DEEPCHOICE_MAX_PENDING_PER_CLIENT", 2),
            queue_timeout_s=_read_positive_float("DEEPCHOICE_QUEUE_TIMEOUT_S", 600.0),
            event_buffer_max=max(10, _read_non_negative_int(
                "DEEPCHOICE_EVENT_BUFFER_MAX", 1000)),
        )


class AdmissionRejected(Exception):
    """A request that the admission controller refuses to accept.

    ``detail`` is the stable machine-readable code the API returns; ``status``
    and ``retry_after`` are the HTTP status and Retry-After to answer with.
    """

    def __init__(self, detail: str, status: int, retry_after: int = 1) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status = status
        self.retry_after = retry_after


@dataclass
class AdmittedRun:
    """One accepted research run: queued or running.

    ``resumed`` / ``resume_attempt`` are carried for the resume path so the
    application can create the orchestrator only when the run is actually
    dispatched.
    """

    task_id: str
    task: dict
    client: str
    resumed: bool = False
    resume_attempt: int = 1
    enqueued_at: float = field(default_factory=time.monotonic)
    started_at: float | None = None
    expiry: asyncio.Task | None = None


class AdmissionController:
    """Global/per-client admission with a FIFO waiting queue.

    ``dispatcher`` is called synchronously with one AdmittedRun when a slot is
    available and the run must be started (the caller schedules it). ``on_fail``
    is called with ``(task_id, code)`` when a queued run reaches a terminal
    failure without ever running (queue timeout, service draining).
    """

    def __init__(
        self,
        settings: AdmissionSettings,
        *,
        dispatcher=None,
        on_fail=None,
    ) -> None:
        self.settings = settings
        self._dispatcher = dispatcher
        self._on_fail = on_fail
        self._active: dict[str, AdmittedRun] = {}
        self._queue: deque[str] = deque()
        self._pending: dict[str, AdmittedRun] = {}
        self._draining = False
        self.accepted = 0
        self.rejected = 0
        self.cancelled = 0
        self.timed_out = 0
        self.drained = 0

    # -- wiring ------------------------------------------------------
    def set_dispatcher(self, dispatcher) -> None:
        self._dispatcher = dispatcher

    def set_on_fail(self, on_fail) -> None:
        self._on_fail = on_fail

    # -- state views -------------------------------------------------
    @property
    def draining(self) -> bool:
        return self._draining

    def is_queued(self, task_id: str) -> bool:
        return task_id in self._pending

    def is_active(self, task_id: str) -> bool:
        return task_id in self._active

    def queue_position(self, task_id: str) -> int | None:
        """1-based live queue position, or None when the run is not queued."""
        try:
            return self._queue.index(task_id) + 1
        except ValueError:
            return None

    def queued_seconds(self, task_id: str) -> float | None:
        pending = self._pending.get(task_id)
        if pending is None:
            return None
        return round(max(0.0, time.monotonic() - pending.enqueued_at), 3)

    def _client_active(self, client: str) -> int:
        return sum(1 for run in self._active.values() if run.client == client)

    def _client_pending(self, client: str) -> int:
        running = self._client_active(client)
        waiting = sum(1 for run in self._pending.values() if run.client == client)
        return running + waiting

    def snapshot(self) -> dict:
        """Counters for observability/load tests (no task payloads, no prose)."""
        return {
            "enabled": self.settings.enabled,
            "draining": self._draining,
            "max_active": self.settings.max_active,
            "max_queued": self.settings.max_queued,
            "max_active_per_client": self.settings.max_active_per_client,
            "max_pending_per_client": self.settings.max_pending_per_client,
            "queue_timeout_s": self.settings.queue_timeout_s,
            "event_buffer_max": self.settings.event_buffer_max,
            "active": len(self._active),
            "queued": len(self._pending),
            "accepted": self.accepted,
            "rejected": self.rejected,
            "cancelled": self.cancelled,
            "timed_out": self.timed_out,
            "drained": self.drained,
        }

    def active_details(self) -> list[dict]:
        """Per-run view of admitted running work (identities and wait times only)."""
        now = time.monotonic()
        rows = []
        for task_id, run in self._active.items():
            rows.append({
                "task_id": task_id,
                "running_s": round(max(0.0, now - (run.started_at or now)), 3),
                "resumed": run.resumed,
                "resume_attempt": run.resume_attempt,
            })
        return rows

    def queue_details(self) -> list[dict]:
        """Per-run view of the waiting queue, in dispatch order.

        The body of the research task is never included: this is an operational
        view (identity, position, wait, resume flag), not a data endpoint.
        """
        now = time.monotonic()
        rows = []
        for position, task_id in enumerate(self._queue, 1):
            run = self._pending.get(task_id)
            if run is None:
                continue
            rows.append({
                "task_id": task_id,
                "queue_position": position,
                "queue_wait_s": round(max(0.0, now - run.enqueued_at), 3),
                "resumed": run.resumed,
                "resume_attempt": run.resume_attempt,
            })
        return rows

    # -- admission ---------------------------------------------------
    def submit(self, task_id: str, task: dict, client: str, *,
               resumed: bool = False, resume_attempt: int = 1) -> dict:
        """Admit one run. Returns ``{"status": "started"}`` or a queued result.

        Raises AdmissionRejected with the documented detail codes. The caller
        must call :meth:`release` when the run reaches any terminal state.
        """
        if self._draining:
            self.rejected += 1
            raise AdmissionRejected("draining", 503, retry_after=10)

        if not self.settings.enabled:
            # Historical behaviour: no global cap, no queue, no per-client limit.
            run = AdmittedRun(task_id=task_id, task=task, client=client,
                              resumed=resumed, resume_attempt=resume_attempt,
                              started_at=time.monotonic())
            self._active[task_id] = run
            self.accepted += 1
            return {"status": "started"}

        per_client_active = self.settings.max_active_per_client
        if per_client_active and self._client_active(client) >= per_client_active:
            self.rejected += 1
            raise AdmissionRejected("client_concurrency", 429, retry_after=1)
        per_client_pending = self.settings.max_pending_per_client
        if per_client_pending and self._client_pending(client) >= per_client_pending:
            self.rejected += 1
            raise AdmissionRejected("client_pending", 429, retry_after=1)

        if len(self._active) < self.settings.max_active:
            run = AdmittedRun(task_id=task_id, task=task, client=client,
                              resumed=resumed, resume_attempt=resume_attempt,
                              started_at=time.monotonic())
            self._active[task_id] = run
            self.accepted += 1
            return {"status": "started"}

        if len(self._queue) >= self.settings.max_queued:
            self.rejected += 1
            raise AdmissionRejected("queue_full", 503, retry_after=5)

        run = AdmittedRun(task_id=task_id, task=task, client=client,
                          resumed=resumed, resume_attempt=resume_attempt)
        self._pending[task_id] = run
        self._queue.append(task_id)
        self.accepted += 1
        run.expiry = asyncio.get_running_loop().create_task(
            self._expire_after(run))
        return {"status": "queued", "queue_position": self.queue_position(task_id)}

    async def _expire_after(self, run: AdmittedRun) -> None:
        """Fail a queued run that waited past the configured timeout."""
        try:
            await asyncio.sleep(self.settings.queue_timeout_s)
        except asyncio.CancelledError:
            return
        if self._pending.get(run.task_id) is not run:
            return
        self._remove_pending(run.task_id, cancel_expiry=False)
        self.timed_out += 1
        if self._on_fail is not None:
            try:
                self._on_fail(run.task_id, "queue_timeout")
            except Exception:
                pass

    def _remove_pending(self, task_id: str, *,
                        cancel_expiry: bool = True) -> AdmittedRun | None:
        run = self._pending.pop(task_id, None)
        if run is None:
            return None
        try:
            self._queue.remove(task_id)
        except ValueError:
            pass
        if run.expiry is not None and cancel_expiry:
            run.expiry.cancel()
        run.expiry = None
        return run

    def cancel_queued(self, task_id: str) -> bool:
        """Remove a queued (not yet running) run. Returns False when not queued."""
        run = self._remove_pending(task_id)
        if run is None:
            return False
        self.cancelled += 1
        return True

    def release(self, task_id: str) -> None:
        """Release a running slot exactly once and dispatch the next queued run."""
        run = self._active.pop(task_id, None)
        if run is None:
            # Not admitted/tracked (e.g. admission disabled): nothing to release.
            return
        self._dispatch_available()

    def _dispatch_available(self) -> None:
        while len(self._active) < self.settings.max_active and self._queue:
            task_id = self._queue.popleft()
            run = self._pending.pop(task_id, None)
            if run is None:
                continue
            if run.expiry is not None:
                run.expiry.cancel()
                run.expiry = None
            run.started_at = time.monotonic()
            self._active[task_id] = run
            if self._dispatcher is None:
                continue
            try:
                self._dispatcher(run)
            except Exception:
                # The application failed to start it; free the slot and keep the
                # queue moving instead of leaking it.
                self._active.pop(task_id, None)
                if self._on_fail is not None:
                    try:
                        self._on_fail(task_id, "start_failed")
                    except Exception:
                        pass

    def begin_draining(self) -> None:
        """Stop accepting work and give every queued run a terminal failure."""
        self._draining = True
        while self._queue:
            task_id = self._queue[0]
            run = self._pending.get(task_id)
            if run is None:
                self._queue.popleft()
                continue
            self._remove_pending(task_id)
            self.drained += 1
            if self._on_fail is not None:
                try:
                    self._on_fail(task_id, "service_draining")
                except Exception:
                    pass

    def start_accepting(self) -> None:
        """Re-open admission after a (re)start of the service.

        Draining is terminal for one process lifetime; a new lifespan (the
        service starting again) must accept work instead of inheriting the
        previous shutdown's flag.
        """
        self._draining = False

    def reset_for_tests(self) -> None:
        """Clear state/counters (tests that reuse one controller across cases)."""
        for run in list(self._pending.values()):
            if run.expiry is not None:
                run.expiry.cancel()
                run.expiry = None
        self._active.clear()
        self._pending.clear()
        self._queue.clear()
        self._draining = False
        self.accepted = self.rejected = self.cancelled = 0
        self.timed_out = self.drained = 0
