"""B3 S2: v1 self-review gap audit on the seeded review evaluation set.

Runs the current self-reviewer (v1) over eval records rebuilt from their archived
snapshots, with the seeded/clean report as the report under review, and measures:

* detection: the gold seam keywords appear in the reviewer's raw JSON response
  (checks notes, knowledge gaps, corrections reasons);
* correction: the reviewer emits a correction whose reason contains the gold
  keywords and the correction is applied (not rejected);
* clean false-positive: clean records that receive any correction;
* cost: tokens and model calls per record.

Detection uses the raw reviewer payload captured around the real ``call_model``;
the production state only records counts, not model prose, so the capture hook is
the only way to score what the reviewer actually said. This is v1 gap measurement,
not a human acceptance record.

Usage::

    # dry structural listing of records (no model calls)
    python scripts/run_review_eval.py --split dev

    # 3-record live smoke (costs tokens; measures per-record cost)
    python scripts/run_review_eval.py --live --split dev --limit 3 --token-cap 400000

    # full dev gap audit
    python scripts/run_review_eval.py --live --split dev --concurrency 2 --token-cap 1800000
"""
from __future__ import annotations

import argparse
import asyncio
import contextvars
import copy
import json
import statistics
import sys
import time
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO))

DEFAULT_EVAL = REPO / "docs" / "increment" / "scratch" / "b3-review-eval-full.json"
DEFAULT_OUTPUT = REPO / "docs" / "increment" / "scratch" / "b3-v1-gap-audit.json"

_CAPTURE: contextvars.ContextVar[list | None] = contextvars.ContextVar(
    "b3_review_capture", default=None)
_CALLBACK_INSTALLED = False


def _install_capture() -> None:
    """Register the LLM diagnostic observer to keep raw payloads and usage.

    The self-reviewer records only counts, so the raw review JSON and token usage
    are captured at the LLM boundary. This also covers the report re-render call
    the reviewer makes through the report generator, which is part of review cost.
    """
    global _CALLBACK_INSTALLED
    from deepchoice.utils import llm

    if _CALLBACK_INSTALLED:
        return

    async def capture(entry: dict) -> None:
        bucket = _CAPTURE.get()
        if bucket is not None:
            bucket.append(entry)

    llm.set_record_callback(capture)
    _CALLBACK_INSTALLED = True


def _release_capture() -> None:
    global _CALLBACK_INSTALLED
    from deepchoice.utils import llm

    llm.set_record_callback(None)
    _CALLBACK_INSTALLED = False


def _compact(value) -> str:
    return " ".join(str(value or "").split())


def _state_for_record(record: dict) -> dict:
    snapshot = json.loads(Path(record["snapshot"]).read_text(encoding="utf-8"))
    state = {
        key: copy.deepcopy(snapshot.get(key))
        for key in ("task", "sub_questions", "adapted_queries", "search_results",
                    "source_scores", "conflicts", "conflict_check",
                    "empty_sources", "partial_failures", "evidence_chains")
        if key in snapshot
    }
    state["report"] = record["report"]
    state["final_recommendation"] = copy.deepcopy(record["final_recommendation"])
    state["confidence"] = record.get("baseline", {}).get("confidence")
    state["knowledge_gaps"] = copy.deepcopy(snapshot.get("knowledge_gaps") or [])
    state["token_usage"] = []
    state["quality_signals"] = []
    return state


def _score_record(record: dict, result: dict, entries: list[dict],
                  usage: list[dict]) -> dict:
    gold = record.get("injection") or {}
    keywords = [str(item) for item in gold.get("detect_keywords") or [] if item]
    payloads = [entry.get("parsed") for entry in entries
                if isinstance(entry.get("parsed"), dict)]
    text = json.dumps(payloads, ensure_ascii=False).lower()
    detection_hits = [keyword for keyword in keywords
                      if keyword.lower() in text]
    last_payload = payloads[-1] if payloads else {}
    corrections = []
    for payload in payloads:
        corrections.extend(item for item in payload.get("corrections") or []
                           if isinstance(item, dict))
    corrections_text = json.dumps(corrections, ensure_ascii=False).lower()
    correction_hits = [keyword for keyword in keywords
                       if keyword.lower() in corrections_text]
    checks = last_payload.get("checks") or []
    checks_failed = sum(1 for check in checks
                        if isinstance(check, dict) and check.get("passed") is False)
    signal = (result.get("quality_signals") or [{}])[0] if result.get(
        "quality_signals") else {}
    applied = int(signal.get("corrections_applied") or 0)
    rejected = int(signal.get("corrections_rejected") or 0)
    role = record.get("role")
    detected = bool(detection_hits)
    corrected = bool(correction_hits) and applied > 0
    if role == "clean":
        # Clean records contain no seeded error. Any emitted correction is counted
        # as a false positive for the seeded-error audit, but clean reports are
        # real low-confidence reports, so a correction can still be legitimate;
        # the report also records the rejected-count separately.
        false_positive = bool(corrections)
    else:
        false_positive = None
    tags = Counter(entry.get("tag") for entry in entries if entry.get("tag"))
    return {
        "case_id": record["case_id"],
        "split": record["split"],
        "role": role,
        "class": record.get("class"),
        "tokens": sum(int(item.get("total_tokens") or 0) for item in usage
                      if isinstance(item, dict)),
        "model_calls": len(usage),
        "call_tags": dict(tags),
        "review_status": signal.get("review_status"),
        "review_validation_error": signal.get("review_validation_error"),
        "review_attempts": signal.get("review_attempts"),
        "passed_count": signal.get("passed_count"),
        "confidence": signal.get("confidence"),
        "checks_failed": checks_failed,
        "gaps_found": len(last_payload.get("knowledge_gaps") or []),
        "corrections_emitted": len(corrections),
        "corrections_applied": applied,
        "corrections_rejected": rejected,
        "detected": detected,
        "detection_hits": detection_hits,
        "corrected": corrected,
        "correction_hits": correction_hits,
        "false_positive": false_positive,
        "gold_expected_fix": gold.get("expected_fix"),
        "payloads": payloads,
    }


async def _review_one(record: dict, semaphore: asyncio.Semaphore,
                      counters: dict) -> dict:
    from deepchoice.agents import self_reviewer as sr

    async with semaphore:
        if counters["live"] and counters["tokens"] >= counters["token_cap"]:
            return {"case_id": record["case_id"], "split": record["split"],
                    "role": record.get("role"), "class": record.get("class"),
                    "skipped": "token_cap_reached"}
        state = _state_for_record(record)
        bucket: list[dict] = []
        token = _CAPTURE.set(bucket)
        started = time.monotonic()
        try:
            result = await sr.SelfReviewerAgent().run(state)
        finally:
            _CAPTURE.reset(token)
        elapsed = round(time.monotonic() - started, 2)
        usage = [entry["usage"] for entry in bucket if entry.get("usage")]
        row = _score_record(record, result, bucket, usage)
        row["elapsed_s"] = elapsed
        row["reviewed_decision_status"] = (result.get("final_recommendation") or {}) \
            .get("decision_status")
        row["reviewed_report_chars"] = len(str(result.get("report") or ""))
        counters["tokens"] += row["tokens"]
        print(f"  [{counters['done'] + 1}] {record['case_id']} "
              f"{record.get('class') or 'clean':22s} "
              f"status={row['review_status']} detected={row['detected']} "
              f"corrected={row['corrected']} fp={row['false_positive']} "
              f"tokens={row['tokens']} ({elapsed}s; total={counters['tokens']})",
              flush=True)
        counters["done"] += 1
        return row


async def run_audit(args) -> dict:
    data = json.loads(Path(args.eval).read_text(encoding="utf-8"))
    records = [record for record in data["records"]
               if record["split"] == args.split]
    if args.cases:
        wanted = {item.strip() for item in args.cases.split(",") if item.strip()}
        records = [record for record in records
                   if record["case_id"] in wanted or record["record_id"] in wanted]
    if args.limit:
        records = records[:args.limit]
    print(f"auditing {len(records)} records (split={args.split}, "
          f"live={bool(args.live)}, concurrency={max(1, args.concurrency)})",
          flush=True)

    counters = {"live": bool(args.live), "tokens": 0,
                "token_cap": args.token_cap, "done": 0}
    if args.live:
        _install_capture()
        semaphore = asyncio.Semaphore(max(1, args.concurrency))
        rows = await asyncio.gather(*[
            _review_one(record, semaphore, counters) for record in records])
    else:
        rows = [{"case_id": record["case_id"], "split": record["split"],
                 "role": record["role"], "class": record.get("class"),
                 "detected": None, "corrected": None, "false_positive": None,
                 "gold_expected_fix": (record.get("injection") or {}).get(
                     "expected_fix")}
                for record in records]
    rows.sort(key=lambda row: (row.get("role") != "seeded",
                               row.get("class") or "", row["case_id"]))

    seeded = [row for row in rows if row.get("role") == "seeded"
              and "skipped" not in row]
    clean = [row for row in rows if row.get("role") == "clean"
             and "skipped" not in row]
    by_class: dict[str, dict] = {}
    for error_class in sorted({str(row.get("class")) for row in seeded}):
        subset = [row for row in seeded if row.get("class") == error_class]
        by_class[error_class] = {
            "n": len(subset),
            "detected": sum(1 for row in subset if row.get("detected")),
            "corrected": sum(1 for row in subset if row.get("corrected")),
            "detection_rate": round(sum(1 for row in subset if row.get("detected"))
                                    / len(subset), 3) if subset else None,
            "correction_rate": round(sum(1 for row in subset if row.get("corrected"))
                                     / len(subset), 3) if subset else None,
            "review_status": dict(Counter(row.get("review_status")
                                          for row in subset)),
        }
    tokens = [row.get("tokens") or 0 for row in rows if "skipped" not in row]
    aggregate = {
        "records": len(rows),
        "seeded": len(seeded),
        "clean": len(clean),
        "seeded_detection_rate": round(
            sum(1 for row in seeded if row.get("detected")) / len(seeded), 3)
        if seeded else None,
        "seeded_correction_rate": round(
            sum(1 for row in seeded if row.get("corrected")) / len(seeded), 3)
        if seeded else None,
        "clean_false_positive_rate": round(
            sum(1 for row in clean if row.get("false_positive")) / len(clean), 3)
        if clean else None,
        "clean_false_positives": sum(1 for row in clean
                                     if row.get("false_positive")),
        "clean_corrections_emitted": sum(int(row.get("corrections_emitted") or 0)
                                         for row in clean),
        "clean_corrections_rejected": sum(int(row.get("corrections_rejected") or 0)
                                          for row in clean),
        "calls_by_tag": dict(Counter(
            tag for row in rows
            for tag, count in (row.get("call_tags") or {}).items()
            for _ in range(int(count)))),
        "review_completed": sum(1 for row in rows
                                if row.get("review_status") == "completed"),
        "review_unavailable": sum(1 for row in rows
                                  if row.get("review_status") == "unavailable"),
        "checks_failed_total": sum(int(row.get("checks_failed") or 0)
                                   for row in rows),
        "corrections_emitted_total": sum(int(row.get("corrections_emitted") or 0)
                                         for row in rows),
        "corrections_applied_total": sum(int(row.get("corrections_applied") or 0)
                                         for row in rows),
        "tokens_total": sum(tokens),
        "tokens_mean": round(statistics.mean(tokens), 1) if tokens else None,
        "model_calls_total": sum(int(row.get("model_calls") or 0) for row in rows),
        "per_class": by_class,
    }
    return {
        "meta": {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "eval": str(args.eval),
            "split": args.split,
            "live": bool(args.live),
            "token_cap": args.token_cap,
            "tokens_spent": counters["tokens"],
            "label": ("B3 S2 v1 self-review gap audit on seeded archived reports; "
                      "detection is keyword-based on the captured raw review JSON"),
        },
        "aggregate": aggregate,
        "rows": rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="B3 v1 self-review gap audit")
    parser.add_argument("--eval", default=str(DEFAULT_EVAL))
    parser.add_argument("--split", default="dev", choices=("dev", "holdout"))
    parser.add_argument("--cases", default=None)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT))
    parser.add_argument("--live", action="store_true",
                        help="call the real reviewer (costs tokens); default dry listing")
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument("--token-cap", type=int, default=1_800_000)
    args = parser.parse_args()

    if args.live:
        from deepchoice.server.env_config import load_environment
        if not load_environment():
            print("warning: no shared dotenv file loaded", flush=True)

    report = asyncio.run(run_audit(args))
    if args.live:
        _release_capture()
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=1),
                      encoding="utf-8")
    print("\n" + json.dumps(report["aggregate"], ensure_ascii=False, indent=1))
    print(f"\naudit written: {output} ({output.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
