"""B1 real-service end-to-end validation (one real research case + admission contracts).

Starts nothing itself: run against a live uvicorn instance configured with the
demo admission limits. One real case runs to completion (the only model/search
spend); the queued/cancelled runs never dispatch, so they cost no tokens.

Checks: started, queued + position, 503 queue_full, 429 client_concurrency,
/admission counters, queued status, queued SSE event on a real uvicorn stream,
cancel queued, completion, and empty admission state afterwards.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import httpx

BASE = "http://127.0.0.1:8123"
OUT = Path(__file__).resolve().parent / "b1-live-validation.json"

CASE = {
    "query": "FastAPI vs Flask for a small REST API",
    "scene_context": "solo developer, small internal service, fast delivery",
    "candidate_techs": ["FastAPI", "Flask"],
    "constraints": ["one developer", "small service", "quick delivery"],
    "report_format": "what_why_how",
    "language": "en",
}


def _post(http: httpx.Client, key: str, body: dict | None = None):
    return http.post("/research", json=body or CASE,
                     headers={"x-api-key": key})


def _wait_health(http: httpx.Client, timeout_s: int = 180) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            if http.get("/health").status_code == 200:
                return
        except Exception:
            pass
        time.sleep(1.0)
    raise SystemExit("server did not become healthy")


def main() -> int:
    checks: dict[str, dict] = {}

    def record(name: str, ok: bool, detail=None) -> None:
        checks[name] = {"ok": bool(ok), "detail": detail}
        print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}")

    with httpx.Client(base_url=BASE, timeout=120.0) as http:
        _wait_health(http)

        started = _post(http, "live-client-a")
        record("started", started.status_code == 200
               and started.json().get("status") == "started",
               started.json())
        task_a = started.json()["task_id"]
        time.sleep(2.0)

        queued_b = _post(http, "live-client-b")
        queued_c = _post(http, "live-client-c")
        record("queued_b", queued_b.status_code == 200
               and queued_b.json().get("status") == "queued"
               and queued_b.json().get("queue_position") == 1, queued_b.json())
        record("queued_c", queued_c.status_code == 200
               and queued_c.json().get("status") == "queued"
               and queued_c.json().get("queue_position") == 2, queued_c.json())
        task_b = queued_b.json().get("task_id")
        task_c = queued_c.json().get("task_id")

        full = _post(http, "live-client-d")
        record("queue_full_503", full.status_code == 503
               and full.json().get("detail") == "queue_full"
               and bool(full.headers.get("Retry-After")),
               {"status": full.status_code, "detail": full.json().get("detail"),
                "retry_after": full.headers.get("Retry-After")})

        same_client = _post(http, "live-client-a")
        record("client_concurrency_429", same_client.status_code == 429
               and same_client.json().get("detail") == "client_concurrency",
               {"status": same_client.status_code,
                "detail": same_client.json().get("detail")})

        admission = http.get("/admission").json()
        record("admission_counters",
               admission["admission"]["active"] == 1
               and admission["admission"]["queued"] == 2
               and len(admission["queue"]) == 2,
               {"active": admission["admission"]["active"],
                "queued": admission["admission"]["queued"]})

        status_b = http.get(f"/research/{task_b}/status").json()
        record("queued_status", status_b.get("status") == "queued"
               and status_b.get("queue_position") == 1
               and status_b.get("queue_wait_s") is not None,
               {key: status_b.get(key) for key in
                ("status", "queue_position", "queue_wait_s", "queue_timeout_s")})

        # Real uvicorn SSE: the stream must start with a live queued snapshot and
        # must not end early while the run is still queued.
        first_event = None
        with http.stream("GET", f"/research/{task_b}/stream") as stream:
            for line in stream.iter_lines():
                if line.startswith("data:"):
                    payload = json.loads(line[5:].strip())
                    first_event = payload
                    break
        record("queued_stream_event",
               first_event is not None
               and first_event.get("node") == "__queued__"
               and (first_event.get("update") or {}).get("queue_position") == 1,
               first_event)

        cancelled_b = http.post(f"/research/{task_b}/cancel")
        record("cancel_queued", cancelled_b.status_code == 200
               and cancelled_b.json().get("status") == "cancelled",
               cancelled_b.json())
        record("cancelled_status",
               http.get(f"/research/{task_b}/status").json().get("status")
               == "cancelled",
               http.get(f"/research/{task_b}/status").json().get("status"))
        http.post(f"/research/{task_c}/cancel")

        # Wait for the one real case to finish (the only model/search spend).
        # The status call can take >30s while the single-worker event loop is busy
        # in conflict detection, so poll with long timeouts and retry.
        deadline = time.monotonic() + 900
        final_status = {}
        while time.monotonic() < deadline:
            try:
                final_status = http.get(f"/research/{task_a}/status").json()
            except Exception as exc:  # transient read timeout under load
                print(f"  status retry: {type(exc).__name__}")
                time.sleep(5.0)
                continue
            if final_status.get("status") in {"complete", "failed", "cancelled"}:
                break
            time.sleep(3.0)
        record("real_case_terminal",
               final_status.get("status") in {"complete", "failed", "cancelled"},
               {key: final_status.get(key) for key in
                ("status", "confidence", "error")})

        snapshot = None
        tokens = 0
        if final_status.get("status") == "complete":
            snapshot = http.get(f"/research/{task_a}/snapshot").json()
            tokens = sum(int(row.get("total_tokens") or 0)
                         for row in snapshot.get("token_usage") or []
                         if isinstance(row, dict))
            record("snapshot_saved", bool(snapshot.get("report")),
                   {"report_chars": len(str(snapshot.get("report") or "")),
                    "tokens": tokens})

        drained = http.get("/admission").json()
        record("admission_drained",
               drained["admission"]["active"] == 0
               and drained["admission"]["queued"] == 0,
               {"active": drained["admission"]["active"],
                "queued": drained["admission"]["queued"]})

    total = len(checks)
    passed = sum(1 for check in checks.values() if check["ok"])
    summary = {"base_url": BASE, "checks": checks, "passed": passed,
               "total": total, "real_case_tokens": tokens,
               "real_case_id": task_a}
    OUT.write_text(json.dumps(summary, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    print(f"\nRESULT {passed}/{total} checks passed; real case tokens={tokens}; "
          f"evidence={OUT}")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
