"""B3 S3: evaluate the two focused v2 review agents on the seeded eval set.

For each record both agents run on the same rebuilt research state, in parallel:

* Agent A (``review_v2_evidence``): unsupported_claim / citation_mismatch /
  retrieval_gap_as_fact findings grounded in the stored evidence and the recorded
  retrieval gaps;
* Agent B (``review_v2_decision``): conflict_contradiction / reversed_comparison /
  constraint_violation findings grounded in the structured decision record.

Scoring mirrors S2 so the two can be compared: keyword-based detection against the
gold label, plus whether the expected agent (the one whose kind set covers the
gold class) mentioned the gold tokens, plus whether a finding has the correct kind
and the gold tokens (the v2 analogue of a correction). Clean records count any
emitted finding as a false positive, with the same caveat as S2.

Usage::

    python scripts/run_review_v2_eval.py --split dev                      # dry listing
    python scripts/run_review_v2_eval.py --live --split dev --limit 2     # smoke
    python scripts/run_review_v2_eval.py --live --split dev --concurrency 2 --token-cap 800000
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import json
import statistics
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO))

from scripts import run_review_eval as base  # noqa: E402

DEFAULT_EVAL = REPO / "docs" / "increment" / "scratch" / "b3-review-eval-full.json"
DEFAULT_OUTPUT = REPO / "docs" / "increment" / "scratch" / "b3-v2-dev-eval.json"
DEFAULT_S2 = REPO / "docs" / "increment" / "scratch" / "b3-v1-gap-audit-summary.json"

_REVIEW_V2 = None


def _review_v2():
    """Import the agents lazily, after the live environment is loaded.

    ``deepchoice.utils.llm`` resolves credentials when it is imported, so importing
    the agents at module import time would freeze empty API keys before
    ``load_environment()`` runs.
    """
    global _REVIEW_V2
    if _REVIEW_V2 is None:
        from deepchoice.agents import review_v2 as module
        _REVIEW_V2 = module
    return _REVIEW_V2


def _expected_tag(error_class: str) -> str:
    module = _review_v2()
    if error_class in module.EVIDENCE_KINDS:
        return module.EvidenceGapReviewerAgent.tag
    if error_class in module.DECISION_KINDS:
        return module.DecisionConsistencyReviewerAgent.tag
    return ""


def _findings(payloads: list[dict], *, kind: str | None = None) -> list[dict]:
    results: list[dict] = []
    for payload in payloads:
        for finding in payload.get("findings") or []:
            if not isinstance(finding, dict):
                continue
            if kind is None or finding.get("kind") == kind:
                results.append(finding)
    return results


def _score(record: dict, findings_a: list[dict], findings_b: list[dict],
           parsed_by_tag: dict[str, list[dict]], usage: list[dict],
           elapsed: float) -> dict:
    gold = record.get("injection") or {}
    keywords = [str(item) for item in gold.get("detect_keywords") or [] if item]
    # The first keyword is the distinctive token of the injected error (fabricated
    # number, wrong title, gap source, reversed winner, ...). A matched finding must
    # contain it; matching any keyword (e.g. just a candidate name) is recorded
    # separately as a looser count.
    primary = keywords[0] if keywords else ""
    expected_tag = _expected_tag(record.get("class") or "")
    expected_payloads = parsed_by_tag.get(expected_tag, [])
    module = _review_v2()
    any_payloads = parsed_by_tag.get(module.EvidenceGapReviewerAgent.tag, []) + \
        parsed_by_tag.get(module.DecisionConsistencyReviewerAgent.tag, [])
    expected_text = json.dumps(expected_payloads, ensure_ascii=False).lower()
    any_text = json.dumps(any_payloads, ensure_ascii=False).lower()
    findings_all = findings_a + findings_b
    findings_text = json.dumps(findings_all, ensure_ascii=False).lower()
    hits_any = [keyword for keyword in keywords if keyword.lower() in any_text]
    hits_expected = [keyword for keyword in keywords
                     if expected_tag and keyword.lower() in expected_text]
    matched = [finding for finding in findings_all
               if finding.get("kind") == record.get("class")
               and primary and primary.lower() in json.dumps(
                   finding, ensure_ascii=False).lower()]
    matched_any = [finding for finding in findings_all
                   if finding.get("kind") == record.get("class")
                   and any(keyword.lower() in json.dumps(
                       finding, ensure_ascii=False).lower() for keyword in keywords)]
    role = record.get("role")
    return {
        "case_id": record["case_id"],
        "record_id": record["record_id"],
        "split": record["split"],
        "role": role,
        "class": record.get("class"),
        "expected_agent": expected_tag or None,
        "primary_keyword": primary or None,
        "tokens": sum(int(item.get("total_tokens") or 0) for item in usage),
        "model_calls": len(usage),
        "elapsed_s": elapsed,
        "findings_a": findings_a,
        "findings_b": findings_b,
        "findings_total": len(findings_all),
        "findings_by_kind": dict(Counter(finding.get("kind")
                                         for finding in findings_all)),
        "detected": bool(hits_any),
        "detection_hits": hits_any,
        "detected_by_expected_agent": bool(hits_expected),
        "expected_agent_hits": hits_expected,
        "matched_finding": bool(matched),
        "matched_finding_count": len(matched),
        "matched_any_keyword": bool(matched_any),
        "clean_emitted_findings": len(findings_all) if role == "clean" else None,
        "findings_text": findings_text,
    }


async def _run_record(record: dict, semaphore: asyncio.Semaphore,
                      counters: dict) -> dict:
    async with semaphore:
        if counters["tokens"] >= counters["token_cap"]:
            return {"case_id": record["case_id"], "record_id": record["record_id"],
                    "split": record["split"], "role": record.get("role"),
                    "class": record.get("class"), "skipped": "token_cap_reached"}
        state = base._state_for_record(record)
        bucket: list[dict] = []
        token = base._CAPTURE.set(bucket)
        started = time.monotonic()
        try:
            module = _review_v2()
            evidence_state = copy.deepcopy(state)
            decision_state = copy.deepcopy(state)
            results = await asyncio.gather(
                module.EvidenceGapReviewerAgent().run(evidence_state),
                module.DecisionConsistencyReviewerAgent().run(decision_state),
            )
        finally:
            base._CAPTURE.reset(token)
        elapsed = round(time.monotonic() - started, 2)
        parsed_by_tag: dict[str, list[dict]] = defaultdict(list)
        usage: list[dict] = []
        for entry in bucket:
            if isinstance(entry.get("parsed"), dict):
                parsed_by_tag[entry.get("tag") or "unknown"].append(entry["parsed"])
            if entry.get("usage"):
                usage.append(entry["usage"])
        row = _score(record, results[0]["findings"], results[1]["findings"],
                     parsed_by_tag, usage, elapsed)
        counters["tokens"] += row["tokens"]
        counters["done"] += 1
        print(f"  [{counters['done']}] {record['case_id']} "
              f"{record.get('class') or 'clean':22s} "
              f"findings={row['findings_total']} detected={row['detected']} "
              f"expected_agent={row['detected_by_expected_agent']} "
              f"matched={row['matched_finding']} tokens={row['tokens']} "
              f"({elapsed}s; total={counters['tokens']})", flush=True)
        return row


async def run_eval(args) -> dict:
    data = json.loads(Path(args.eval).read_text(encoding="utf-8"))
    records = [record for record in data["records"]
               if record["split"] == args.split]
    if args.cases:
        wanted = {item.strip() for item in args.cases.split(",") if item.strip()}
        records = [record for record in records
                   if record["case_id"] in wanted or record["record_id"] in wanted]
    if args.limit:
        records = records[:args.limit]
    print(f"evaluating v2 agents on {len(records)} records "
          f"(split={args.split}, live={bool(args.live)})", flush=True)

    counters = {"tokens": 0, "token_cap": args.token_cap, "done": 0}
    if args.live:
        base._install_capture()
        semaphore = asyncio.Semaphore(max(1, args.concurrency))
        rows = await asyncio.gather(*[
            _run_record(record, semaphore, counters) for record in records])
    else:
        rows = [{"case_id": record["case_id"], "record_id": record["record_id"],
                 "split": record["split"], "role": record["role"],
                 "class": record.get("class"), "findings_total": None,
                 "detected": None, "detected_by_expected_agent": None,
                 "matched_finding": None}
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
            "detected_by_expected_agent": sum(
                1 for row in subset if row.get("detected_by_expected_agent")),
            "matched_finding": sum(1 for row in subset
                                   if row.get("matched_finding")),
            "detection_rate": round(sum(1 for row in subset if row.get("detected"))
                                    / len(subset), 3) if subset else None,
            "expected_agent_rate": round(
                sum(1 for row in subset if row.get("detected_by_expected_agent"))
                / len(subset), 3) if subset else None,
            "matched_finding_rate": round(
                sum(1 for row in subset if row.get("matched_finding"))
                / len(subset), 3) if subset else None,
            "tokens_mean": round(statistics.mean(
                row.get("tokens") or 0 for row in subset), 1) if subset else None,
        }
    tokens = [row.get("tokens") or 0 for row in rows if "skipped" not in row]
    clean_findings = [row for row in clean
                      if (row.get("findings_total") or 0) > 0]
    aggregate = {
        "records": len(rows),
        "seeded": len(seeded),
        "clean": len(clean),
        "seeded_detection_rate": round(
            sum(1 for row in seeded if row.get("detected")) / len(seeded), 3)
        if seeded else None,
        "seeded_expected_agent_rate": round(
            sum(1 for row in seeded if row.get("detected_by_expected_agent"))
            / len(seeded), 3) if seeded else None,
        "seeded_matched_finding_rate": round(
            sum(1 for row in seeded if row.get("matched_finding"))
            / len(seeded), 3) if seeded else None,
        "clean_with_findings": len(clean_findings),
        "clean_with_findings_rate": round(len(clean_findings) / len(clean), 3)
        if clean else None,
        "clean_findings_total": sum(int(row.get("findings_total") or 0)
                                    for row in clean),
        "findings_total": sum(int(row.get("findings_total") or 0) for row in rows
                              if "skipped" not in row),
        "tokens_total": sum(tokens),
        "tokens_mean": round(statistics.mean(tokens), 1) if tokens else None,
        "model_calls_total": sum(int(row.get("model_calls") or 0) for row in rows),
        "by_kind": dict(Counter(finding.get("kind") for row in rows
                                for finding in (row.get("findings_a") or [])
                                + (row.get("findings_b") or []))),
        "per_class": by_class,
    }

    comparison = {}
    s2_path = Path(args.s2)
    if s2_path.is_file():
        s2 = json.loads(s2_path.read_text(encoding="utf-8"))
        comparison = {
            "s2_per_class": s2.get("aggregate", {}).get("per_class", {}),
            "s2_overall": {
                "seeded_detection_rate": s2.get("aggregate", {}).get(
                    "seeded_detection_rate"),
                "seeded_correction_rate": s2.get("aggregate", {}).get(
                    "seeded_correction_rate"),
                "clean_false_positive_rate": s2.get("aggregate", {}).get(
                    "clean_false_positive_rate"),
            },
        }
    return {
        "meta": {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "eval": str(args.eval),
            "split": args.split,
            "live": bool(args.live),
            "token_cap": args.token_cap,
            "tokens_spent": counters["tokens"],
            "agents": [_review_v2().EvidenceGapReviewerAgent.tag,
                       _review_v2().DecisionConsistencyReviewerAgent.tag],
            "label": ("B3 S3 v2 focused review agents on seeded archived "
                      "reports; findings-form, not report rewriting"),
        },
        "aggregate": aggregate,
        "comparison": comparison,
        "rows": rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="B3 v2 focused review-agent eval")
    parser.add_argument("--eval", default=str(DEFAULT_EVAL))
    parser.add_argument("--split", default="dev", choices=("dev", "holdout"))
    parser.add_argument("--cases", default=None)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT))
    parser.add_argument("--live", action="store_true",
                        help="call the real agents (costs tokens); default dry listing")
    parser.add_argument("--concurrency", type=int, default=2)
    parser.add_argument("--token-cap", type=int, default=800_000)
    parser.add_argument("--s2", default=str(DEFAULT_S2))
    args = parser.parse_args()

    if args.live:
        from deepchoice.server.env_config import load_environment
        if not load_environment():
            print("warning: no shared dotenv file loaded", flush=True)

    report = asyncio.run(run_eval(args))
    if args.live:
        base._release_capture()
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=1),
                      encoding="utf-8")
    print("\n" + json.dumps(report["aggregate"], ensure_ascii=False, indent=1))
    print(f"\neval written: {output} ({output.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
