"""B2 report review scoring: deterministic structural checks + an AI-assisted rubric.

Reads the B2 full-experiment JSON (reports + run metadata), resolves each report's
case/task and archived evidence titles, and scores every run:

* deterministic: report structural checklist (from benchmarks/report_quality),
  citation integrity against the archived source titles, decision/confidence;
* AI-assisted rubric (``--live``): answers_question, conditions_and_gaps_stated,
  evidence_calibrated, unsupported_claim_count (0-5), critical_error_c4.

This is an AI-assisted review, not a human acceptance record: it is used to compare
budget tiers on one pilot, and the report must say so. The judge is temperature 0
and gets only the report + task + the archived cited titles (not the full bodies).

Usage::

    python scripts/review_budget_reports.py --input docs/increment/scratch/b2-evidence-budget-full.json
    python scripts/review_budget_reports.py --live --concurrency 4 --token-cap 600000 \
        --input ... --output docs/increment/scratch/b2-report-review.json
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import statistics
import sys
import time
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO))

DEFAULT_INPUT = REPO / "docs" / "increment" / "scratch" / "b2-evidence-budget-full.json"
DEFAULT_OUTPUT = REPO / "docs" / "increment" / "scratch" / "b2-report-review.json"
BUDGETS = (12000, 24000, 32000, 48000)

JUDGE_PROMPT = """You are a strict reviewer for a technology-selection research report.

Task question: {query}
Declared constraints: {constraints}
Declared candidates: {candidates}

Report under review (Markdown):
---
{report}
---

Judge only what the report itself and the task say. Return a single JSON object with:
- "answers_question": true/false — does it help choose (tendency, reasons, conditions that would change it)?
- "conditions_and_gaps_stated": true/false — are conditions, uncertainties and limitations explicit?
- "evidence_calibrated": true/false — are decisive claims attributed to applicable cited evidence, and are secondary/community sources kept from becoming hard gates?
- "unsupported_claim_count": integer 0-5 — number of decisive claims that cite no applicable source or are contradicted by the cited source (cap at 5; 0 if none).
- "critical_error_c4": true/false — would any claim mislead the decision (fabricated threshold/constraint, wrong attribution row, retrieval gap stated as product fact, contradictory decision branches, unstated current-stack premise driving the ranking)?
- "critical_error_note": one short sentence (empty string if none).

Return valid JSON only."""

_CITATION = re.compile(
    r"\[Source:\s*([^\]]+)\]|(?<!\[)Source:\s*([^\n]+)")


def _extract_citations(report: str) -> list[str]:
    """Citation labels in either the bracketed or bare ``Source:`` form.

    Report formats normally emit ``[Source: title]``, but some generated reports
    omit the brackets or use a bare inline ``Source: ...``; both are citations and
    are therefore measured, while their title text is trimmed to the registry title
    by the prefix match below.
    """
    labels = []
    for match in _CITATION.finditer(report):
        raw = match.group(1) or match.group(2) or ""
        label = _compact(raw)
        # Trim sentence punctuation that follows a bare inline citation.
        label = label.rstrip(".;,。；，")
        if label:
            labels.append(label)
    return labels


def _compact(value) -> str:
    return " ".join(str(value or "").split())


def _norm_title(value: str) -> str:
    return _compact(value).lower()


def _load_cases(path: Path) -> dict[str, dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    cases = data["cases"] if isinstance(data, dict) else data
    return {case["id"]: case for case in cases}


def _evidence_titles(snapshot_path: str | None) -> set[str]:
    if not snapshot_path:
        return set()
    try:
        snapshot = json.loads(Path(snapshot_path).read_text(encoding="utf-8"))
    except Exception:
        return set()
    titles = set()
    for chain in snapshot.get("evidence_chains") or []:
        for source in chain.get("sources") or []:
            title = source.get("title")
            if title:
                titles.add(_norm_title(title))
    return titles


def _title_matches(cited: str, titles: set[str]) -> bool:
    """Match a report citation label to a registry title.

    Report renderers append a locatable path suffix to auto deep-documentation
    titles ("<owner> — deep documentation — <path>"), so an exact match is not
    required: a registry title that prefixes the label is the same source.
    """
    label = _norm_title(cited)
    if label in titles:
        return True
    return any(label.startswith(title + " — ") or label.startswith(title + " - ")
               for title in titles)


def _structural(run: dict, case: dict) -> dict:
    from benchmarks.report_quality import evaluate_report

    task = case.get("task") or {}
    candidates = [str(item) for item in task.get("candidate_techs") or []]
    tech_a = candidates[0] if candidates else ""
    tech_b = candidates[1] if len(candidates) > 1 else ""
    report = str(run.get("report") or "")
    checks = evaluate_report(report, tech_a, tech_b)

    titles = _evidence_titles(run.get("snapshot"))
    cited = _extract_citations(report)
    matched = sum(1 for title in cited if _title_matches(title, titles))
    return {
        "structural_grade": checks.get("grade"),
        "structural_pass_count": checks.get("pass_count"),
        "structural_checks": checks.get("checks"),
        "citation_citations": len(cited),
        "citation_matched": matched,
        "citation_unmatched": len(cited) - matched,
        "citation_integrity": (round(matched / len(cited), 4) if cited else 0.0),
    }


async def _judge(run: dict, case: dict, usage: list) -> dict:
    from deepchoice.utils.llm import call_model

    task = case.get("task") or {}
    prompt = JUDGE_PROMPT.format(
        query=task.get("query", ""),
        constraints="; ".join(str(item) for item in task.get("constraints") or []) or "-",
        candidates=", ".join(str(item) for item in task.get("candidate_techs") or []),
        report=str(run.get("report") or ""),
    )
    try:
        result = await call_model(
            [{"role": "user", "content": prompt}], model="deepseek-flash",
            response_format="json", tag="b2_report_review", usage=usage)
        if not isinstance(result, dict):
            result = {}
        return {
            "judge_ok": bool(result),
            "answers_question": bool(result.get("answers_question")),
            "conditions_and_gaps_stated": bool(
                result.get("conditions_and_gaps_stated")),
            "evidence_calibrated": bool(result.get("evidence_calibrated")),
            "unsupported_claim_count": min(
                5, max(0, int(result.get("unsupported_claim_count") or 0))),
            "critical_error_c4": bool(result.get("critical_error_c4")),
            "critical_error_note": str(result.get("critical_error_note") or "")[:200],
        }
    except Exception as exc:  # noqa: BLE001 - one judge failure must not stop the batch
        return {"judge_ok": False, "judge_error": f"{type(exc).__name__}: {exc}"}


async def run_review(args) -> dict:
    data = json.loads(Path(args.input).read_text(encoding="utf-8"))
    runs = data["runs"]
    if args.limit:
        runs = runs[:args.limit]
    cases = _load_cases(Path(args.cases_file))
    print(f"reviewing {len(runs)} reports; live={bool(args.live)} "
          f"concurrency={max(1, args.concurrency)}", flush=True)

    usage: list[dict] = []
    spent = 0
    semaphore = asyncio.Semaphore(max(1, args.concurrency))
    rows: list[dict] = []

    async def review_one(position: int, run: dict) -> None:
        nonlocal spent
        case = cases.get(run.get("case_id")) or {}
        row = {
            "case_id": run.get("case_id"),
            "category": run.get("category"),
            "scene": run.get("scene"),
            "budget_chars": run.get("budget_chars"),
            "repeat_index": run.get("repeat_index", 0),
            "tokens": run.get("tokens"),
            "decision_status": run.get("decision_status"),
            "confidence": run.get("confidence"),
            "evidence": run.get("evidence"),
            "report_chars": run.get("report_chars"),
        }
        row.update(_structural(run, case))
        if args.live:
            async with semaphore:
                if spent >= args.token_cap:
                    row["judge_ok"] = False
                    row["judge_error"] = "token_cap_reached"
                else:
                    judged = await _judge(run, case, usage)
                    row.update(judged)
                    spent = sum(int(item.get("total_tokens") or 0)
                                for item in usage)
                    print(f"  [{position + 1}/{len(runs)}] {row['case_id']} "
                          f"budget={row['budget_chars']} "
                          f"c4={row.get('critical_error_c4')} "
                          f"unsupported={row.get('unsupported_claim_count')} "
                          f"calibrated={row.get('evidence_calibrated')} "
                          f"(spent={spent})", flush=True)
        rows.append(row)

    await asyncio.gather(*[review_one(position, run)
                           for position, run in enumerate(runs)])
    rows.sort(key=lambda row: (row["budget_chars"], row["case_id"],
                               row.get("repeat_index", 0)))

    aggregate = {}
    for budget in BUDGETS:
        subset = [row for row in rows if row["budget_chars"] == budget]
        if not subset:
            continue
        judged = [row for row in subset if row.get("judge_ok")]
        structural_pass = [row.get("structural_pass_count") or 0 for row in subset]
        aggregate[budget] = {
            "n": len(subset),
            "judged": len(judged),
            "structural_grade": dict(Counter(
                row.get("structural_grade") for row in subset)),
            "mean_structural_pass_count": round(statistics.mean(structural_pass), 2),
            "citation_integrity_mean": round(statistics.mean(
                row.get("citation_integrity") or 0 for row in subset), 4),
            "answers_question_rate": (round(sum(1 for row in judged
                                                if row.get("answers_question"))
                                            / len(judged), 3) if judged else None),
            "conditions_rate": (round(sum(1 for row in judged
                                          if row.get("conditions_and_gaps_stated"))
                                      / len(judged), 3) if judged else None),
            "evidence_calibrated_rate": (round(sum(1 for row in judged
                                                   if row.get("evidence_calibrated"))
                                               / len(judged), 3) if judged else None),
            "c4_rate": (round(sum(1 for row in judged
                                  if row.get("critical_error_c4"))
                              / len(judged), 3) if judged else None),
            "mean_unsupported_claims": (round(statistics.mean(
                row.get("unsupported_claim_count") or 0 for row in judged), 2)
                if judged else None),
            "decision_status": dict(Counter(row.get("decision_status")
                                            for row in subset)),
        }
    return {
        "meta": {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "input": str(args.input),
            "live": bool(args.live),
            "reports": len(rows),
            "judge_calls": len(usage),
            "judge_tokens": spent,
            "label": ("AI-assisted rubric review of B2 budget reports; not a "
                      "human acceptance record"),
        },
        "aggregate": aggregate,
        "rows": rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="B2 report review scoring")
    parser.add_argument("--input", default=str(DEFAULT_INPUT))
    parser.add_argument("--cases-file",
                        default=str(REPO / "benchmarks" / "cases_formal_200.json"))
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT))
    parser.add_argument("--live", action="store_true",
                        help="run the AI rubric judge (costs tokens); default structural only")
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--token-cap", type=int, default=600_000)
    args = parser.parse_args()

    if args.live:
        from deepchoice.server.env_config import load_environment
        if not load_environment():
            print("warning: no shared dotenv file loaded", flush=True)

    report = asyncio.run(run_review(args))
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=1),
                      encoding="utf-8")
    print("\n" + json.dumps(report["aggregate"], ensure_ascii=False, indent=1))
    print(f"\nreview written: {output} "
          f"(judge tokens: {report['meta']['judge_tokens']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
