"""B3 S4b: precision review of sampled v2 findings.

The v2 agents are high-recall detectors (dev: 181 findings, only 27 match a gold
label). Before any correction integration, a sample of findings is graded against
what the reviewer was allowed to see: the archived stored bodies, the recorded
retrieval gaps and the structured decision record. This is an AI-assisted
precision estimate, not a human acceptance record.

Sampling (deterministic, stratified):
  * gold_matched : findings on seeded records whose kind equals the injected class
                   and whose text contains a gold keyword (targeted true positives);
  * clean        : findings on clean records (no seeded error);
  * other_seeded : remaining findings on seeded records (other candidates).

Usage::

    python scripts/review_finding_precision.py                 # list sample only
    python scripts/review_finding_precision.py --live --limit 30 --token-cap 250000
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO))

DEFAULT_EVAL = REPO / "docs" / "increment" / "scratch" / "b3-review-eval-full.json"
DEFAULT_INPUTS = (
    REPO / "docs" / "increment" / "scratch" / "b3-v2-dev-eval.json",
    REPO / "docs" / "increment" / "scratch" / "b3-v2-holdout-eval.json",
)
DEFAULT_OUTPUT = REPO / "docs" / "increment" / "scratch" / "b3-v2-finding-precision.json"

JUDGE_PROMPT = """You are verifying one review finding for a technology-selection
research report. Judge it only against the material given here (the stored bodies the
reviewer could see, the recorded retrieval gaps, and the structured decision record).

Task question: {query}
Declared constraints: {constraints}
Declared candidates: {candidates}

Finding under review:
- kind: {kind}
- claim: {claim}
- evidence reference: {evidence_ref}
- why: {why}

Report excerpt around the claim:
{report_excerpt}

Stored evidence bodies for the referenced/cited sources (only these count as support):
{evidence_bodies}

Recorded retrieval gaps (sources that were never retrieved):
{gaps}

Structured decision record:
{decision_record}

Decide:
- "valid_issue": the finding is a genuine, decision-relevant problem in the report
  given only the material above (e.g. the cited body does not state the claim, the
  claim comes from a recorded gap, the comparison conflicts with the ranked options /
  trade-offs / recorded conflict resolution, or the recommendation violates a stated
  constraint).
- "invalid": the finding is wrong or unsupported by the material above.
- "uncertain": the material is insufficient, ambiguous, or the finding is not
  decision-relevant enough to grade.

Return JSON only: {{"verdict": "valid_issue|invalid|uncertain", "reason": "one sentence"}}"""

_CITATION = re.compile(r"\[Source:\s*([^\]]+)\]|(?<!\[)Source:\s*([^\n]+)")


def _compact(value, limit: int = 0) -> str:
    text = " ".join(str(value or "").split())
    if limit and len(text) > limit:
        return text[:limit - 1] + "…"
    return text


def _norm(value: str) -> str:
    return _compact(value).lower()


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _finding_matches_gold(record: dict, finding: dict) -> bool:
    gold = record.get("injection") or {}
    keywords = [str(item) for item in gold.get("detect_keywords") or [] if item]
    if finding.get("kind") != record.get("class") or not keywords:
        return False
    # Primary keyword = the distinctive token of the injected error. Matching only
    # a secondary keyword (e.g. a candidate name) is too loose for precision groups.
    primary = keywords[0].lower()
    text = json.dumps(finding, ensure_ascii=False).lower()
    return primary in text


def build_pool(records_by_id: dict[str, dict], inputs: list[Path]) -> list[dict]:
    pool: list[dict] = []
    for path in inputs:
        if not path.is_file():
            continue
        data = _load(path)
        split = data["meta"]["split"]
        for row in data["rows"]:
            record = records_by_id.get(row.get("record_id"))
            if record is None:
                continue
            findings = (row.get("findings_a") or []) + (row.get("findings_b") or [])
            for index, finding in enumerate(findings):
                if record["role"] == "clean":
                    group = "clean"
                elif _finding_matches_gold(record, finding):
                    group = "gold_matched"
                else:
                    group = "other_seeded"
                pool.append({
                    "split": split,
                    "record_id": record["record_id"],
                    "case_id": record["case_id"],
                    "role": record["role"],
                    "class": record.get("class"),
                    "finding_index": index,
                    "kind": finding.get("kind"),
                    "claim": finding.get("claim"),
                    "evidence_ref": finding.get("evidence_ref"),
                    "why": finding.get("why"),
                    "confidence": finding.get("confidence"),
                    "group": group,
                    "gold_matched": group == "gold_matched",
                })
    return pool


def sample_pool(pool: list[dict], total: int = 30) -> list[dict]:
    """Deterministic stratified sample: one third per group, stable ordering."""
    per_group = max(1, total // 3)
    chosen: list[dict] = []
    for group in ("gold_matched", "clean", "other_seeded"):
        subset = sorted((item for item in pool if item["group"] == group),
                        key=lambda item: (item["split"], item["record_id"],
                                          item["kind"] or "",
                                          _compact(item["claim"])))
        chosen.extend(subset[:per_group])
    # Fill remaining slots from the largest group deterministically.
    if len(chosen) < total:
        used = {(item["record_id"], item["kind"], item["claim"]) for item in chosen}
        extra = sorted((item for item in pool
                        if (item["record_id"], item["kind"], item["claim"]) not in used),
                       key=lambda item: (item["group"], item["split"],
                                         item["record_id"], item["kind"] or ""))
        chosen.extend(extra[:total - len(chosen)])
    return chosen


def _snapshot_titles_and_bodies(snapshot: dict) -> tuple[list[str], dict[str, str]]:
    titles: list[str] = []
    bodies: dict[str, str] = {}
    for chain in snapshot.get("evidence_chains") or []:
        for source in chain.get("sources") or []:
            title = _compact(source.get("title"))
            if not title:
                continue
            titles.append(title)
            body = source.get("body") or source.get("body_content") or \
                source.get("snippet") or ""
            if body and title not in bodies:
                bodies[title] = _compact(body)
    return titles, bodies


def _match_title(label: str, titles: list[str]) -> str | None:
    label = _norm(label)
    for title in titles:
        if label == _norm(title) or label.startswith(_norm(title) + " — "):
            return title
    return None


def _record_context(record: dict, finding: dict) -> dict:
    snapshot = _load(Path(record["snapshot"]))
    titles, bodies = _snapshot_titles_and_bodies(snapshot)
    referenced = []
    for match in _CITATION.finditer(str(finding.get("claim") or "")):
        referenced.append(_compact(match.group(1) or match.group(2) or ""))
    referenced.append(_compact(finding.get("evidence_ref") or ""))
    evidence_bodies = []
    used = set()
    for label in referenced:
        title = _match_title(label, titles)
        if title and title not in used:
            used.add(title)
            evidence_bodies.append(f"- {title}: "
                                   f"{_compact(bodies.get(title), 1_200)}")
        if len(evidence_bodies) >= 2:
            break
    gaps = snapshot.get("empty_sources") or []
    conflicts = []
    for conflict in (snapshot.get("conflicts") or [])[:4]:
        if isinstance(conflict, dict):
            conflicts.append({
                "claim_a": _compact(conflict.get("claim_a"), 140),
                "claim_b": _compact(conflict.get("claim_b"), 140),
                "resolution": _compact(conflict.get("resolution"), 60),
            })
    report = str(record.get("report") or "")
    claim = _compact(finding.get("claim"))
    position = -1
    if claim:
        probe = claim[:40]
        position = report.find(probe)
    if position >= 0:
        excerpt = report[max(0, position - 300):position + 500]
    else:
        excerpt = claim or "(claim not found verbatim in report)"
    return {
        "report_excerpt": _compact(excerpt, 800),
        "evidence_bodies": "\n".join(evidence_bodies) or "(no stored body matched)",
        "gaps": json.dumps(gaps, ensure_ascii=False)[:1_000] or "(none)",
        "decision_record": json.dumps({
            "winner": (snapshot.get("final_recommendation") or {}).get("winner"),
            "decision_status": (snapshot.get("final_recommendation") or {}).get(
                "decision_status"),
            "ranked_options": (snapshot.get("final_recommendation") or {}).get(
                "ranked_options"),
            "trade_offs": (snapshot.get("final_recommendation") or {}).get(
                "trade_offs"),
            "conflicts": conflicts,
        }, ensure_ascii=False)[:2_500],
    }


async def _judge(item: dict, record: dict, usage: list[dict]) -> dict:
    from deepchoice.utils.llm import call_model

    task = record.get("task") or {}
    context = _record_context(record, item)
    prompt = JUDGE_PROMPT.format(
        query=_compact(task.get("query"), 400),
        constraints="; ".join(str(c) for c in task.get("constraints") or []) or "-",
        candidates=", ".join(str(c) for c in task.get("candidate_techs") or []),
        kind=item.get("kind"),
        claim=_compact(item.get("claim"), 500),
        evidence_ref=_compact(item.get("evidence_ref"), 200),
        why=_compact(item.get("why"), 400),
        **context,
    )
    result = await call_model(
        [{"role": "user", "content": prompt}], model="deepseek-flash",
        response_format="json", tag="finding_precision", usage=usage)
    verdict = _compact((result or {}).get("verdict"), 30).lower()
    if verdict not in {"valid_issue", "invalid", "uncertain"}:
        verdict = "uncertain"
    return {"verdict": verdict,
            "reason": _compact((result or {}).get("reason"), 300)}


async def run_review(args) -> dict:
    eval_data = _load(Path(args.eval))
    records_by_id = {record["record_id"]: record
                     for record in eval_data["records"]}
    pool = build_pool(records_by_id, [Path(path) for path in args.inputs])
    sample = sample_pool(pool, args.limit or 30)
    print(f"pool={len(pool)} findings "
          f"(groups: {dict(Counter(item['group'] for item in pool))}); "
          f"sample={len(sample)} "
          f"(groups: {dict(Counter(item['group'] for item in sample))})",
          flush=True)
    if not args.live:
        for item in sample:
            print(f"  {item['group']:13s} {item['split']:7s} "
                  f"{item['record_id']:16s} {item['kind']:22s} "
                  f"{_compact(item['claim'], 100)}")
        return {"meta": {"live": False, "pool": len(pool),
                         "sample": len(sample)},
                "rows": sample}

    from deepchoice.server.env_config import load_environment
    load_environment()

    usage: list[dict] = []
    spent = 0
    semaphore = asyncio.Semaphore(max(1, args.concurrency))
    rows: list[dict] = []

    async def judge_one(index: int, item: dict) -> None:
        nonlocal spent
        async with semaphore:
            if spent >= args.token_cap:
                rows.append({**item, "verdict": "skipped_token_cap"})
                return
            record = records_by_id[item["record_id"]]
            local_usage: list[dict] = []
            try:
                judged = await _judge(item, record, local_usage)
            except Exception as exc:  # noqa: BLE001 - one judge failure is not fatal
                judged = {"verdict": "uncertain",
                          "reason": f"judge_error: {type(exc).__name__}"}
            usage.extend(local_usage)
            spent = sum(int(entry.get("total_tokens") or 0) for entry in usage)
            row = {**item, **judged,
                   "tokens": sum(int(entry.get("total_tokens") or 0)
                                 for entry in local_usage)}
            rows.append(row)
            print(f"  [{index + 1}/{len(sample)}] {item['group']:13s} "
                  f"{item['record_id']:16s} {item['kind']:22s} "
                  f"-> {judged['verdict']} (spent={spent})", flush=True)

    await asyncio.gather(*[judge_one(index, item)
                           for index, item in enumerate(sample)])
    total = {"valid_issue": 0, "invalid": 0, "uncertain": 0}
    by_group: dict[str, dict] = defaultdict(
        lambda: {"valid_issue": 0, "invalid": 0, "uncertain": 0})
    by_kind: dict[str, dict] = defaultdict(
        lambda: {"valid_issue": 0, "invalid": 0, "uncertain": 0})
    for row in rows:
        verdict = row.get("verdict")
        if verdict not in total:
            continue
        total[verdict] += 1
        by_group[row["group"]][verdict] += 1
        by_kind[str(row.get("kind"))][verdict] += 1
    decided = total["valid_issue"] + total["invalid"]
    aggregate = {
        "sample": len(rows),
        "graded": total["valid_issue"] + total["invalid"] + total["uncertain"],
        "valid_issue": total["valid_issue"],
        "invalid": total["invalid"],
        "uncertain": total["uncertain"],
        "precision_decided": round(total["valid_issue"] / decided, 3)
        if decided else None,
        "precision_including_uncertain": round(
            total["valid_issue"] / len(rows), 3) if rows else None,
        "by_group": {group: dict(counts) for group, counts in by_group.items()},
        "by_kind": {kind: dict(counts) for kind, counts in by_kind.items()},
        "judge_tokens": spent,
        "label": ("AI-assisted precision estimate of sampled v2 findings, "
                  "graded only against stored bodies/gaps/decision record"),
    }
    return {"meta": {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                     "inputs": [str(path) for path in args.inputs],
                     "live": True, "limit": args.limit,
                     "token_cap": args.token_cap, "tokens_spent": spent},
            "aggregate": aggregate, "rows": rows}


def main() -> int:
    parser = argparse.ArgumentParser(description="B3 v2 finding precision review")
    parser.add_argument("--eval", default=str(DEFAULT_EVAL))
    parser.add_argument("--inputs", nargs="+",
                        default=[str(path) for path in DEFAULT_INPUTS])
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT))
    parser.add_argument("--limit", type=int, default=30)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--token-cap", type=int, default=250_000)
    args = parser.parse_args()

    report = asyncio.run(run_review(args))
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=1),
                      encoding="utf-8")
    if args.live:
        print("\n" + json.dumps(report["aggregate"], ensure_ascii=False, indent=1))
    print(f"\nprecision review written: {output} "
          f"({output.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
