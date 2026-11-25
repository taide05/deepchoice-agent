"""Admission scheduler load test (B1) — fake runner, no LLM or Tavily calls.

Sends a burst of ``POST /research`` requests through the real ASGI app with the
real admission boundary, but replaces the research pipeline with a sleeping fake
runner. It measures **scheduling behaviour** (accepted/queued/rejected, queue
wait, active/queued peaks, terminal states), not model latency. A model-backed
run of the same script would be a different experiment and is not claimed here.

Usage::

    python scripts/load_admission.py
    python scripts/load_admission.py --clients 30 --per-client 2 --fake-run-s 0.5
    python scripts/load_admission.py --json-out docs/increment/scratch/load.json

Documented demo configuration used by default (overridable from the caller's
environment before the app module is imported):

    DEEPCHOICE_MAX_ACTIVE_RESEARCH=2
    DEEPCHOICE_MAX_QUEUED=8
    DEEPCHOICE_MAX_ACTIVE_PER_CLIENT=1
    DEEPCHOICE_MAX_PENDING_PER_CLIENT=2
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import sys
import time
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO))

# Deterministic run: never read a developer's deployment dotenv here.
os.environ["DEEPCHOICE_ENV_FILE"] = str(REPO / "scripts" / "load-admission-no-env")
os.environ.setdefault("DEEPCHOICE_MAX_ACTIVE_RESEARCH", "2")
os.environ.setdefault("DEEPCHOICE_MAX_QUEUED", "8")
os.environ.setdefault("DEEPCHOICE_MAX_ACTIVE_PER_CLIENT", "1")
os.environ.setdefault("DEEPCHOICE_MAX_PENDING_PER_CLIENT", "2")
os.environ.setdefault("DEEPCHOICE_QUEUE_TIMEOUT_S", "600")

import httpx  # noqa: E402

import deepchoice.server.app as app_module  # noqa: E402

_FAKE = {"seconds": 0.5}
_STARTED_AT: dict[str, float] = {}
_FINISHED_AT: dict[str, float] = {}


async def _fake_research_run(task_id: str, orchestrator=None, resume: bool = False):
    """Stand-in for _run_research: holds the slot, then marks the run complete."""
    _STARTED_AT[task_id] = time.monotonic()
    try:
        await asyncio.sleep(_FAKE["seconds"])
        entry = app_module._active_tasks.get(task_id)
        if entry is not None and entry.get("status") not in {"cancelled", "failed"}:
            entry["status"] = "complete"
            entry["result"] = {}
            entry["queue"].put_nowait(app_module._STREAM_DONE)
    finally:
        app_module._admission.release(task_id)
        _FINISHED_AT[task_id] = time.monotonic()


async def _no_checkpointer():
    return None


def _percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round(fraction * (len(ordered) - 1)))))
    return round(ordered[index], 3)


async def run_load(clients: int, per_client: int, fake_run_s: float) -> dict:
    _FAKE["seconds"] = fake_run_s
    app_module._run_research = _fake_research_run
    app_module._get_sqlite_saver = _no_checkpointer
    controller = app_module._admission
    app_module._active_tasks.clear()

    peaks = {"active": 0, "queued": 0}
    stop_polling = asyncio.Event()

    async def _poll_peaks():
        while not stop_polling.is_set():
            snapshot = controller.snapshot()
            peaks["active"] = max(peaks["active"], snapshot["active"])
            peaks["queued"] = max(peaks["queued"], snapshot["queued"])
            await asyncio.sleep(0.01)

    transport = httpx.ASGITransport(app=app_module.app)
    results: list[dict] = []
    started_at = time.monotonic()
    async with httpx.AsyncClient(transport=transport, base_url="http://loadtest") as http:
        poller = asyncio.create_task(_poll_peaks())

        async def submit(client_index: int, request_index: int) -> dict:
            submitted = time.monotonic()
            response = await http.post(
                "/research",
                json={"query": f"load-test client {client_index} request {request_index}"},
                headers={"x-api-key": f"load-client-{client_index}"},
            )
            body = response.json() if response.content else {}
            return {
                "client": f"load-client-{client_index}",
                "submitted_at": submitted,
                "http_status": response.status_code,
                "status": body.get("status"),
                "detail": body.get("detail"),
                "queue_position": body.get("queue_position"),
                "task_id": body.get("task_id"),
            }

        results = await asyncio.gather(*[
            submit(client_index, request_index)
            for client_index in range(clients)
            for request_index in range(per_client)
        ])

        accepted = [item for item in results if item["http_status"] == 200]
        rejected = [item for item in results if item["http_status"] != 200]

        # Wait until the accepted runs have drained the scheduler.
        deadline = time.monotonic() + max(30.0, fake_run_s * (len(accepted) + 10))
        while time.monotonic() < deadline:
            snapshot = controller.snapshot()
            if snapshot["active"] == 0 and snapshot["queued"] == 0:
                break
            await asyncio.sleep(0.02)
        terminal = Counter()
        for item in accepted:
            entry = app_module._active_tasks.get(item["task_id"]) or {}
            terminal[entry.get("status", "missing")] += 1

        # Per-client pending probe: fill the two active slots with other clients,
        # then a fresh client queues two runs and its third request must be
        # rejected with client_pending (the pending limit counts running+queued).
        probe: dict = {}
        async def empty_active():
            for _ in range(int(max(2.0, fake_run_s) * 100)):
                snapshot = controller.snapshot()
                if snapshot["active"] == 0 and snapshot["queued"] == 0:
                    return True
                await asyncio.sleep(0.02)
            return False

        await empty_active()
        # One holder per client so the per-client active limit does not reject
        # the second holder before the queue is exercised.
        holders = [await submit(1000 + index, 0) for index in range(2)]
        probe_requests = [await submit(2000, index) for index in range(3)]
        probe = {
            "holders": [{"http_status": item["http_status"],
                         "status": item["status"]} for item in holders],
            "requests": [{"http_status": item["http_status"],
                          "status": item["status"],
                          "detail": item["detail"]} for item in probe_requests],
            "client_pending_seen": any(
                item["detail"] == "client_pending" for item in probe_requests),
        }
        await empty_active()

        stop_polling.set()
        await poller
        duration = round(time.monotonic() - started_at, 2)

    queued_waits = [
        round(_STARTED_AT[item["task_id"]] - item["submitted_at"], 3)
        for item in accepted
        if item["status"] == "queued" and item["task_id"] in _STARTED_AT
    ]
    rejected_details = Counter(item["detail"] or f"http_{item['http_status']}"
                               for item in rejected)
    started_count = sum(1 for item in accepted if item["status"] == "started")
    queued_count = sum(1 for item in accepted if item["status"] == "queued")
    summary = {
        "label": ("admission scheduler load test (fake runner; scheduling only, "
                  "NOT model latency)"),
        "config": controller.snapshot(),
        "requests": len(results),
        "accepted": len(accepted),
        "started": started_count,
        "queued": queued_count,
        "rejected": len(rejected),
        "rejected_by_detail": dict(rejected_details),
        "queue_wait_s": {
            "n": len(queued_waits),
            "p50": _percentile(queued_waits, 0.50),
            "p95": _percentile(queued_waits, 0.95),
        },
        "active_peak": peaks["active"],
        "queued_peak": peaks["queued"],
        "accepted_terminal_status": dict(terminal),
        "all_accepted_terminal": (
            len(terminal) > 0
            and all(status in {"complete", "failed", "cancelled"} for status in terminal)
            and sum(terminal.values()) == len(accepted)
        ),
        "client_pending_probe": probe,
        "duration_s": duration,
    }
    if accepted and queued_waits:
        summary["queue_wait_s"]["mean"] = round(statistics.mean(queued_waits), 3)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description="Admission scheduler load test")
    parser.add_argument("--clients", type=int, default=30)
    parser.add_argument("--per-client", type=int, default=2)
    parser.add_argument("--fake-run-s", type=float, default=0.5)
    parser.add_argument("--json-out", type=str, default=None)
    args = parser.parse_args()

    summary = asyncio.run(run_load(args.clients, args.per_client, args.fake_run_s))
    if args.json_out:
        path = Path(args.json_out)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(summary, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    snap = summary["config"]
    print(
        "admission load summary: "
        f"{summary['requests']} requests, accepted={summary['accepted']} "
        f"({summary['started']} started + {summary['queued']} queued), "
        f"rejected={summary['rejected']} {summary['rejected_by_detail']}, "
        f"queue wait p50={summary['queue_wait_s']['p50']}s "
        f"p95={summary['queue_wait_s']['p95']}s, "
        f"active peak={summary['active_peak']} (cap {snap['max_active']}), "
        f"queued peak={summary['queued_peak']} (cap {snap['max_queued']}), "
        f"all accepted terminal={summary['all_accepted_terminal']}, "
        f"client_pending 429={summary['client_pending_probe']['client_pending_seen']} "
        "--- scheduler load test, fake runner, NOT model latency"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
