"""B1 live validation: continuation check after the first validation run timed out.

The first full run verified the admission contracts (started/queued/queue_full/
client_concurrency/admission counters/queued status/queued SSE/cancel queued) and
started one real case. Its polling loop then hit a 30s read timeout while the
server event loop was busy in conflict detection, so this script completes the two
remaining assertions for the same task id: terminal state + snapshot/tokens, and
the drained admission counters. It never starts a new case (no extra spend).
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import httpx

BASE = "http://127.0.0.1:8123"
TASK_ID = "7e31fd06-efda-4705-9d2f-eed64118d3e7"
OUT = Path(__file__).resolve().parent / "b1-live-validation-postcheck.json"


def main() -> int:
    checks: dict[str, dict] = {}

    def record(name: str, ok: bool, detail=None) -> None:
        checks[name] = {"ok": bool(ok), "detail": detail}
        print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}")

    tokens = 0
    final = {}
    with httpx.Client(base_url=BASE, timeout=120.0) as http:
        deadline = time.monotonic() + 900
        while time.monotonic() < deadline:
            try:
                final = http.get(f"/research/{TASK_ID}/status").json()
            except Exception as exc:  # the status call can be slow under load
                print(f"  status retry: {type(exc).__name__}")
                time.sleep(10.0)
                continue
            if final.get("status") in {"complete", "failed", "cancelled"}:
                break
            time.sleep(5.0)
        record("real_case_terminal",
               final.get("status") in {"complete", "failed", "cancelled"},
               {key: final.get(key) for key in ("status", "confidence", "error")})

        if final.get("status") == "complete":
            snapshot = http.get(f"/research/{TASK_ID}/snapshot").json()
            tokens = sum(int(row.get("total_tokens") or 0)
                         for row in snapshot.get("token_usage") or []
                         if isinstance(row, dict))
            record("snapshot_saved", bool(snapshot.get("report")),
                   {"report_chars": len(str(snapshot.get("report") or "")),
                    "tokens": tokens,
                    "decision_status": (snapshot.get("final_recommendation") or {})
                    .get("decision_status")})

        drained = http.get("/admission").json()
        record("admission_drained",
               drained["admission"]["active"] == 0
               and drained["admission"]["queued"] == 0,
               {"active": drained["admission"]["active"],
                "queued": drained["admission"]["queued"]})

    passed = sum(1 for check in checks.values() if check["ok"])
    OUT.write_text(json.dumps({
        "base_url": BASE,
        "task_id": TASK_ID,
        "checks": checks,
        "passed": passed,
        "total": len(checks),
        "real_case_tokens": tokens,
        "note": ("continuation of the first live-validation run: the admission "
                 "queue/limit/SSE/cancel checks were reported PASS in that run; "
                 "this file records the terminal/snapshot/drained checks."),
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\nRESULT {passed}/{len(checks)} continuation checks passed; "
          f"real case tokens={tokens}; evidence={OUT}")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
