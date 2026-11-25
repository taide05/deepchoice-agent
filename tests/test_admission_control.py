"""Tests for the bounded admission controller (B1).

The controller is deliberately synchronous inside the event loop: submit/release
check-and-mutate atomically, and the dispatcher callback is invoked when a slot
frees. These tests pin the documented behaviour: FIFO global cap, per-client
running and pending limits, queue position/timeout, draining, and exactly-once
slot release.
"""
import asyncio

import pytest

from deepchoice.server.admission import (
    AdmissionController,
    AdmissionRejected,
    AdmissionSettings,
)


def settings(**overrides) -> AdmissionSettings:
    base = dict(
        max_active=2,
        max_queued=3,
        max_active_per_client=10,
        max_pending_per_client=10,
        queue_timeout_s=600.0,
        event_buffer_max=1000,
    )
    base.update(overrides)
    return AdmissionSettings(**base)


class Recorder:
    def __init__(self):
        self.started = []
        self.failures = []

    def dispatch(self, run):
        self.started.append(run.task_id)

    def on_fail(self, task_id, code):
        self.failures.append((task_id, code))


def controller(**overrides):
    recorder = Recorder()
    ctrl = AdmissionController(
        settings(**overrides), dispatcher=recorder.dispatch,
        on_fail=recorder.on_fail)
    return ctrl, recorder


@pytest.mark.asyncio
async def test_global_cap_queue_and_fifo_dispatch():
    ctrl, rec = controller()
    assert ctrl.submit("t1", {}, "c1")["status"] == "started"
    assert ctrl.submit("t2", {}, "c2")["status"] == "started"
    assert ctrl.submit("t3", {}, "c3") == {"status": "queued", "queue_position": 1}
    assert ctrl.submit("t4", {}, "c4")["queue_position"] == 2
    assert ctrl.submit("t5", {}, "c5")["queue_position"] == 3
    with pytest.raises(AdmissionRejected) as excinfo:
        ctrl.submit("t6", {}, "c6")
    assert excinfo.value.detail == "queue_full"
    assert excinfo.value.status == 503

    snapshot = ctrl.snapshot()
    assert snapshot["active"] == 2
    assert snapshot["queued"] == 3
    assert snapshot["accepted"] == 5
    assert snapshot["rejected"] == 1

    ctrl.release("t1")
    assert rec.started == ["t3"]
    assert ctrl.snapshot()["queued"] == 2
    assert ctrl.queue_position("t4") == 1

    # Releasing an unknown/finished task must not free a second slot.
    ctrl.release("t1")
    assert rec.started == ["t3"]
    assert ctrl.snapshot()["active"] == 2


@pytest.mark.asyncio
async def test_per_client_active_limit():
    ctrl, _ = controller(max_active=3, max_active_per_client=1)
    ctrl.submit("a1", {}, "client-a")
    with pytest.raises(AdmissionRejected) as excinfo:
        ctrl.submit("a2", {}, "client-a")
    assert excinfo.value.detail == "client_concurrency"
    assert excinfo.value.status == 429
    # Another client is unaffected.
    assert ctrl.submit("b1", {}, "client-b")["status"] == "started"


@pytest.mark.asyncio
async def test_per_client_pending_limit_includes_queue():
    ctrl, _ = controller(max_active=1, max_queued=5,
                         max_active_per_client=1, max_pending_per_client=2)
    # The only running slot goes to a different client, so this client's requests
    # are queued: pending counts running + queued.
    ctrl.submit("other", {}, "client-other")
    ctrl.submit("a1", {}, "client-a")          # queued  -> pending == 1
    ctrl.submit("a2", {}, "client-a")          # queued  -> pending == 2
    with pytest.raises(AdmissionRejected) as excinfo:
        ctrl.submit("a3", {}, "client-a")
    assert excinfo.value.detail == "client_pending"
    assert excinfo.value.status == 429


@pytest.mark.asyncio
async def test_cancel_queued_removes_it_and_keeps_positions_live():
    ctrl, _ = controller(max_active=1, max_queued=3)
    ctrl.submit("r1", {}, "c1")
    ctrl.submit("q1", {}, "c2")
    ctrl.submit("q2", {}, "c3")
    assert ctrl.queue_position("q2") == 2
    assert ctrl.cancel_queued("q1") is True
    assert ctrl.queue_position("q2") == 1
    assert ctrl.cancel_queued("q1") is False
    snapshot = ctrl.snapshot()
    assert snapshot["queued"] == 1
    assert snapshot["cancelled"] == 1
    # A cancelled queued run never consumes a slot: releasing the active one
    # dispatches q2 only.
    ctrl.release("r1")
    assert ctrl.snapshot()["active"] == 1


@pytest.mark.asyncio
async def test_queue_timeout_emits_terminal_failure_once():
    ctrl, rec = controller(max_active=1, max_queued=2, queue_timeout_s=0.05)
    ctrl.submit("r1", {}, "c1")
    ctrl.submit("q1", {}, "c2")
    await asyncio.sleep(0.2)
    assert rec.failures == [("q1", "queue_timeout")]
    snapshot = ctrl.snapshot()
    assert snapshot["queued"] == 0
    assert snapshot["timed_out"] == 1
    # The timed-out run is gone; releasing the active slot dispatches nothing.
    ctrl.release("r1")
    assert rec.started == []


@pytest.mark.asyncio
async def test_draining_fails_queued_and_refuses_new_work():
    ctrl, rec = controller(max_active=1, max_queued=2)
    ctrl.submit("r1", {}, "c1")
    ctrl.submit("q1", {}, "c2")
    ctrl.begin_draining()
    assert rec.failures == [("q1", "service_draining")]
    assert ctrl.draining is True
    assert ctrl.snapshot()["drained"] == 1
    with pytest.raises(AdmissionRejected) as excinfo:
        ctrl.submit("new", {}, "c3")
    assert excinfo.value.detail == "draining"
    assert excinfo.value.status == 503


@pytest.mark.asyncio
async def test_disabled_keeps_immediate_start_without_limits():
    ctrl, _ = controller(max_active=0, max_queued=0,
                         max_active_per_client=1, max_pending_per_client=2)
    for index in range(5):
        assert ctrl.submit(f"t{index}", {}, "one-client")["status"] == "started"
    assert ctrl.snapshot()["enabled"] is False
    assert ctrl.snapshot()["active"] == 5


@pytest.mark.asyncio
async def test_dispatcher_failure_frees_the_slot_and_reports_start_failed():
    def bad_dispatch(run):
        raise RuntimeError("cannot start")

    failures = []
    ctrl = AdmissionController(
        settings(max_active=1, max_queued=1), dispatcher=bad_dispatch,
        on_fail=lambda task_id, code: failures.append((task_id, code)))
    ctrl.submit("r1", {}, "c1")
    ctrl.submit("q1", {}, "c2")
    ctrl.release("r1")
    assert failures == [("q1", "start_failed")]
    assert ctrl.snapshot()["active"] == 0


def test_settings_from_env_defaults_and_overrides(monkeypatch):
    for name in ("DEEPCHOICE_MAX_ACTIVE_RESEARCH", "DEEPCHOICE_MAX_QUEUED",
                 "DEEPCHOICE_MAX_ACTIVE_PER_CLIENT",
                 "DEEPCHOICE_MAX_PENDING_PER_CLIENT",
                 "DEEPCHOICE_QUEUE_TIMEOUT_S", "DEEPCHOICE_EVENT_BUFFER_MAX"):
        monkeypatch.delenv(name, raising=False)
    defaults = AdmissionSettings.from_env()
    assert defaults.enabled is False
    assert defaults.max_active == 0
    assert defaults.max_queued == 0
    assert defaults.max_active_per_client == 1
    assert defaults.max_pending_per_client == 2
    assert defaults.queue_timeout_s == 600.0
    assert defaults.event_buffer_max == 1000

    monkeypatch.setenv("DEEPCHOICE_MAX_ACTIVE_RESEARCH", "2")
    monkeypatch.setenv("DEEPCHOICE_MAX_QUEUED", "8")
    monkeypatch.setenv("DEEPCHOICE_MAX_ACTIVE_PER_CLIENT", "1")
    monkeypatch.setenv("DEEPCHOICE_MAX_PENDING_PER_CLIENT", "2")
    monkeypatch.setenv("DEEPCHOICE_QUEUE_TIMEOUT_S", "12.5")
    monkeypatch.setenv("DEEPCHOICE_EVENT_BUFFER_MAX", "25")
    configured = AdmissionSettings.from_env()
    assert configured.enabled is True
    assert (configured.max_active, configured.max_queued) == (2, 8)
    assert configured.queue_timeout_s == 12.5
    assert configured.event_buffer_max == 25

    # Invalid/negative values fall back to defaults instead of breaking requests.
    monkeypatch.setenv("DEEPCHOICE_MAX_ACTIVE_RESEARCH", "-1")
    monkeypatch.setenv("DEEPCHOICE_QUEUE_TIMEOUT_S", "0")
    monkeypatch.setenv("DEEPCHOICE_EVENT_BUFFER_MAX", "3")
    fallback = AdmissionSettings.from_env()
    assert fallback.max_active == 0
    assert fallback.queue_timeout_s == 600.0
    assert fallback.event_buffer_max == 10


@pytest.mark.asyncio
async def test_operational_details_do_not_leak_task_bodies():
    ctrl, _ = controller(max_active=1, max_queued=2)
    ctrl.submit("t1", {"query": "internal question"}, "c1")
    ctrl.submit("t2", {"query": "internal question"}, "c2")

    active = ctrl.active_details()
    assert len(active) == 1
    assert set(active[0]) == {"task_id", "running_s", "resumed", "resume_attempt"}
    assert active[0]["task_id"] == "t1"
    assert active[0]["running_s"] >= 0

    queue = ctrl.queue_details()
    assert len(queue) == 1
    assert set(queue[0]) == {"task_id", "queue_position", "queue_wait_s",
                             "resumed", "resume_attempt"}
    assert queue[0]["task_id"] == "t2"
    assert queue[0]["queue_position"] == 1
    assert queue[0]["queue_wait_s"] >= 0
    assert "task" not in queue[0]
