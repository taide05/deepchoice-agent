"""B2 full-experiment analysis: aggregate the 12x4 offline replay results.

Reads docs/increment/scratch/b2-evidence-budget-full.json, prints aggregate tables
and per-case transitions, and writes a trimmed summary JSON (no report bodies)
that is safe to commit next to the B2 report.
"""
from __future__ import annotations

import json
import statistics
from collections import Counter, defaultdict
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
FULL = REPO / "docs/increment/scratch/b2-evidence-budget-full.json"
SUMMARY = REPO / "docs/increment/scratch/b2-evidence-budget-full-summary.json"
BUDGETS = (12000, 24000, 32000, 48000)


def main() -> None:
    data = json.loads(FULL.read_text(encoding="utf-8"))
    runs = data["runs"]
    meta = data["meta"]
    trimmed = {"meta": meta, "runs": [
        {key: value for key, value in run.items() if key != "report"}
        for run in runs
    ]}
    SUMMARY.write_text(json.dumps(trimmed, ensure_ascii=False, indent=1),
                       encoding="utf-8")

    by_budget: dict[int, list[dict]] = defaultdict(list)
    for run in runs:
        by_budget[run["budget_chars"]].append(run)

    print("## aggregate per budget")
    print("| budget | runs | tokens total | tokens mean | visible_ratio mean | "
          "omitted_sources mean | decision_hits mean | report_chars mean | "
          "citations mean | status distribution | confidence distribution |")
    print("|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---|")
    for budget in BUDGETS:
        rows = by_budget[budget]
        tokens = [row["tokens"] for row in rows]
        evidence = [row["evidence"] for row in rows]
        print(
            f"| {budget} | {len(rows)} | {sum(tokens)} | "
            f"{round(statistics.mean(tokens), 1)} | "
            f"{round(statistics.mean(e['visible_ratio'] for e in evidence), 3)} | "
            f"{round(statistics.mean(e['omitted_sources'] for e in evidence), 1)} | "
            f"{round(statistics.mean(e['decision_window_hits'] for e in evidence), 1)} | "
            f"{round(statistics.mean(row['report_chars'] for row in rows), 1)} | "
            f"{round(statistics.mean(row['report_source_citations'] for row in rows), 1)} | "
            f"{dict(Counter(row['decision_status'] for row in rows))} | "
            f"{dict(Counter(row['confidence'] for row in rows))} |")

    # Per-case status / winner transitions across budgets (paired view).
    print("\n## per-case decision status by budget")
    by_case: dict[str, dict[int, dict]] = defaultdict(dict)
    for run in runs:
        by_case[run["case_id"]][run["budget_chars"]] = run
    for case_id in sorted(by_case):
        row = by_case[case_id]
        statuses = [f"{budget}:{row[budget]['decision_status']}"
                    for budget in BUDGETS if budget in row]
        winners = [f"{budget}:{row[budget]['winner'] or '-'}"
                   for budget in BUDGETS if budget in row]
        print(f"- {case_id}: " + " | ".join(statuses))
        distinct_winners = {row[budget]["winner"] for budget in BUDGETS
                            if budget in row}
        if len(distinct_winners) > 1:
            print("    winner varies: " + " | ".join(winners))

    # Budget effect summaries.
    print("\n## budget pairwise deltas vs 32k baseline")
    for other in (12000, 24000, 48000):
        token_delta = []
        ratio_delta = []
        for case_id, row in by_case.items():
            if 32000 in row and other in row:
                token_delta.append(row[other]["tokens"] - row[32000]["tokens"])
                ratio_delta.append(row[other]["evidence"]["visible_ratio"]
                                   - row[32000]["evidence"]["visible_ratio"])
        print(f"- {other} vs 32000: token delta mean={round(statistics.mean(token_delta), 1)} "
              f"median={round(statistics.median(token_delta), 1)}; "
              f"coverage delta mean={round(statistics.mean(ratio_delta), 3)}")

    status_counts = {
        budget: dict(Counter(row["decision_status"]
                             for row in by_budget[budget]))
        for budget in BUDGETS
    }
    print("\nstatus distributions:", json.dumps(status_counts))
    print("\nsummary written:", SUMMARY, SUMMARY.stat().st_size, "bytes")
    print("full json:", FULL, FULL.stat().st_size, "bytes")


if __name__ == "__main__":
    main()
