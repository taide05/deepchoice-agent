"""B2 supplement analysis: repeat-cell variance + citation-title integrity sample."""
from __future__ import annotations

import json
import statistics
from collections import Counter, defaultdict
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
SCRATCH = REPO / "docs/increment/scratch"
REPEAT = SCRATCH / "b2-repeat-cells.json"
FULL = SCRATCH / "b2-evidence-budget-full.json"
OUT = SCRATCH / "b2-repeat-and-citation-analysis.json"


def _compact(value: str) -> str:
    return " ".join(str(value or "").split())


def _norm(value: str) -> str:
    return _compact(value).lower()


def _title_matches(cited: str, titles: set[str]) -> bool:
    """Match a report citation label against the registry titles.

    Report renderers append a locatable path suffix to auto deep-doc titles
    ("<owner> — deep documentation — <path>"), so an exact title match is not
    required: a registry title that is the label's prefix is the same source.
    """
    label = _norm(cited)
    if label in titles:
        return True
    return any(label.startswith(title + " — ") or label.startswith(title + " - ")
               for title in titles)


def main() -> None:
    repeats = json.loads(REPEAT.read_text(encoding="utf-8"))["runs"]
    cells: dict[tuple[str, int], list[dict]] = defaultdict(list)
    for run in repeats:
        cells[(run["case_id"], run["budget_chars"])].append(run)

    print("## repeat cells (same case, same budget, 3 runs)")
    print("| case | budget | statuses | tokens min/mean/max | coverage |")
    print("|---|---|---|---|---|")
    cell_rows = []
    for (case_id, budget), runs in sorted(cells.items()):
        tokens = [run["tokens"] for run in runs]
        statuses = [run["decision_status"] for run in runs]
        row = {
            "case_id": case_id,
            "budget_chars": budget,
            "runs": len(runs),
            "statuses": statuses,
            "status_disagreement": len(set(statuses)) > 1,
            "tokens_min": min(tokens),
            "tokens_mean": round(statistics.mean(tokens), 1),
            "tokens_max": max(tokens),
            "tokens_range_ratio": round(max(tokens) / min(tokens), 2),
            "visible_ratio": runs[0]["evidence"]["visible_ratio"],
        }
        cell_rows.append(row)
        print(f"| {case_id} | {budget} | {statuses} | "
              f"{row['tokens_min']}/{row['tokens_mean']}/{row['tokens_max']} | "
              f"{row['visible_ratio']} |")

    disagreeing = sum(1 for row in cell_rows if row["status_disagreement"])
    print(f"\nstatus disagreement cells: {disagreeing}/{len(cell_rows)}")

    # Citation title integrity sample across the 48 full-experiment reports.
    full = json.loads(FULL.read_text(encoding="utf-8"))["runs"]
    unmatched = Counter()
    total_citations = 0
    unmatched_total = 0
    zero_citation: list[tuple[str, int]] = []
    per_budget_citations: dict[int, dict] = defaultdict(
        lambda: {"citations": 0, "matched": 0})
    for run in full:
        snapshot_path = run.get("snapshot")
        titles = set()
        try:
            snapshot = json.loads(Path(snapshot_path).read_text(encoding="utf-8"))
            for chain in snapshot.get("evidence_chains") or []:
                for source in chain.get("sources") or []:
                    if source.get("title"):
                        titles.add(_norm(source["title"]))
        except Exception:
            pass
        report = str(run.get("report") or "")
        import re

        cited = []
        for match in re.finditer(
                r"\[Source:\s*([^\]]+)\]|(?<!\[)Source:\s*([^\n]+)", report):
            label = _compact(match.group(1) or match.group(2) or "")
            label = label.rstrip(".;,。；，")
            if label:
                cited.append(label)
        budget = int(run.get("budget_chars") or 0)
        total_citations += len(cited)
        per_budget_citations[budget]["citations"] += len(cited)
        if not cited:
            zero_citation.append((run.get("case_id"), budget))
        for title in cited:
            if _title_matches(title, titles):
                per_budget_citations[budget]["matched"] += 1
            else:
                unmatched[_compact(title)] += 1
                unmatched_total += 1
    print(f"\ncitation titles: total={total_citations} "
          f"unmatched={unmatched_total} "
          f"({round(100 * unmatched_total / total_citations, 1)}%; "
          f"path-suffix display labels count as matches)")
    print("top unmatched citation titles:")
    for title, count in unmatched.most_common(15):
        print(f"  {count}x {title[:100]}")
    corrected = {
        budget: {
            "citations": data["citations"],
            "matched": data["matched"],
            "integrity": round(data["matched"] / data["citations"], 4)
            if data["citations"] else None,
        }
        for budget, data in sorted(per_budget_citations.items())
    }
    print("\ncorrected citation integrity by budget:",
          json.dumps(corrected, ensure_ascii=False))

    # Join the judge review aggregate (AI-assisted) for one compact report table.
    review = {}
    review_path = SCRATCH / "b2-report-review.json"
    if review_path.is_file():
        review = json.loads(review_path.read_text(encoding="utf-8")).get(
            "aggregate", {})

    OUT.write_text(json.dumps({
        "repeat_cells": cell_rows,
        "status_disagreement_cells": disagreeing,
        "citation_totals": {
            "citations": total_citations,
            "unmatched": unmatched_total,
            "unmatched_ratio": round(unmatched_total / total_citations, 4)
            if total_citations else 0.0,
            "by_budget": corrected,
            "zero_citation_reports": zero_citation,
            "top_unmatched": unmatched.most_common(30),
            "note": ("report display labels append a path suffix to "
                     "auto deep-documentation titles; matching by registry-title "
                     "prefix is the honest comparison"),
        },
        "review_aggregate": review,
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    print("\nanalysis written:", OUT)


if __name__ == "__main__":
    main()
