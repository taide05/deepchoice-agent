"""B0 report tables: clean 30-case spot check + formal-200 aggregate tables.

Reads docs/increment/scratch/b0_snapshot_audit.json (already produced), writes
docs/increment/scratch/b0_report_tables.json and prints Markdown tables.
Read-only; no data mutation.
"""
from __future__ import annotations

import json
import statistics
from collections import Counter
from pathlib import Path

AUDIT = Path("docs/increment/scratch/b0_snapshot_audit.json")
OUT = Path("docs/increment/scratch/b0_report_tables.json")


def main() -> None:
    rows = json.loads(AUDIT.read_text(encoding="utf-8"))["rows"]
    matched = [r for r in rows if r.get("matched_formal_200")]
    per_case: dict[str, dict] = {}
    for row in matched:
        cid = row["case_id"]
        cur = per_case.get(cid)
        if cur is None or row["date"] > cur["date"]:
            per_case[cid] = row
    ordered = [per_case[cid] for cid in sorted(per_case)]
    assert len(ordered) == 200, len(ordered)

    # clean 30 distinct cases, evenly spaced over the sorted 200 (covers all cats)
    picks = [ordered[round(i * (len(ordered) - 1) / 29)] for i in range(30)]
    assert len({r["case_id"] for r in picks}) == 30

    def dist(key: str) -> dict:
        vals = [r[key] for r in ordered]
        return {"p50": statistics.median(vals), "min": min(vals), "max": max(vals),
                "mean": round(statistics.mean(vals), 1)}

    tables = {
        "spot_check_30": [
            {
                "case_id": r["case_id"], "category": r["category"], "scene": r["scene"],
                "date": r["date"], "sources": r["sources"],
                "body_sources": r["sources_with_body_text"],
                "body_chars": r["body_chars_total"],
                "package_stored_chars": r["package_stored_chars"],
                "budget": r["budget_values"],
                "citation_registry_fields": r["citation_registry_fields"],
                "conflicts": r["conflicts"],
            }
            for r in picks
        ],
        "formal200": {
            "n": len(ordered),
            "sources_per_case": dist("sources"),
            "body_sources_per_case": dist("sources_with_body_text"),
            "body_chars_total": dist("body_chars_total"),
            "report_chars": dist("report_chars"),
            "token_total": dist("token_total"),
            "citation_registry_fields": dist("citation_registry_fields"),
            "decision_status": dict(Counter(r["decision_status"] for r in ordered)),
            "confidence": dict(Counter(r["confidence"] for r in ordered)),
            "with_citation_registry": sum(1 for r in ordered if r["citation_registry_fields"] > 0),
            "with_conflicts": sum(1 for r in ordered if r["conflicts"] > 0),
            "conflict_counts": dict(Counter(r["conflicts"] for r in ordered)),
            "empty_sources_nonzero": sum(1 for r in ordered if r["empty_sources"] > 0),
            "partial_failures_nonzero": sum(1 for r in ordered if r["partial_failures"] > 0),
            "knowledge_gaps_nonzero": sum(1 for r in ordered if r["knowledge_gaps"] > 0),
            "ranked_options_ge2": sum(1 for r in ordered if r["ranked_options"] >= 2),
            "trade_offs_ge3": sum(1 for r in ordered if r["trade_offs"] >= 3),
        },
    }
    OUT.write_text(json.dumps(tables, ensure_ascii=False, indent=1), encoding="utf-8")

    print("## 30-case spot check")
    print("| case_id | category | scene | date | sources | body sources | body chars | package stored | budget | citation fields | conflicts |")
    print("|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|")
    for r in tables["spot_check_30"]:
        print(f"| {r['case_id']} | {r['category']} | {r['scene']} | {r['date']} | "
              f"{r['sources']} | {r['body_sources']} | {r['body_chars']} | "
              f"{r['package_stored_chars']} | {r['budget']} | "
              f"{r['citation_registry_fields']} | {r['conflicts']} |")
    print()
    print("## formal-200 aggregates")
    print(json.dumps(tables["formal200"], ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
