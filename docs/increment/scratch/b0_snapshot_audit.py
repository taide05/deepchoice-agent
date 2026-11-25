"""B0 read-only audit of archived research snapshots (DeepChoice B0 precheck).

Scans D:\\deepchoice-data\\outputs\\*/research_snapshot.json and reports:
  - schema completeness (task / evidence_chains / final_recommendation / ...)
  - source counts and how many sources carry a body (text + metadata)
  - per-case evidence text length and how many cases exceed 12k/24k/32k/48k
  - category / scene coverage against benchmarks/cases_formal_200.json
  - recorded effective evidence budget (quality_signals.evidence_input_budget_chars)
  - B3 feasibility proxies: reports with enough body text / citation registry

Writes JSON detail to docs/increment/scratch/b0_snapshot_audit.json and prints an
ASCII summary. Read-only w.r.t. data and product code.
"""
from __future__ import annotations

import datetime
import json
import statistics
from collections import Counter, defaultdict
from pathlib import Path

OUTPUTS = Path(r"D:\deepchoice-data\outputs")
CASES_FILE = Path("benchmarks/cases_formal_200.json")
OUT_JSON = Path("docs/increment/scratch/b0_snapshot_audit.json")
THRESHOLDS = (12_000, 24_000, 32_000, 48_000)


def compact(value) -> str:
    return " ".join(str(value or "").split())


def source_text(src: dict) -> str:
    """Mirror deepchoice.utils.candidate_identity.source_content field order."""
    for key in ("content", "body", "snippet"):
        value = src.get(key)
        if isinstance(value, str) and value.strip():
            return compact(value)
    return ""


def load_cases() -> dict[str, dict]:
    data = json.loads(CASES_FILE.read_text(encoding="utf-8"))
    cases = data["cases"] if isinstance(data, dict) else data
    index = {}
    for case in cases:
        task = case.get("task") or {}
        for text in (compact(task.get("query")), compact(case.get("query"))):
            if text:
                index[text] = case
    return index


def main() -> None:
    case_index = load_cases()
    files = sorted(OUTPUTS.glob("*/research_snapshot.json"))
    print(f"snapshots found: {len(files)}")

    rows = []
    load_errors = []
    for i, path in enumerate(files, 1):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001 - audit must not stop on one file
            load_errors.append({"path": str(path), "error": repr(exc)})
            continue
        mtime = datetime.datetime.fromtimestamp(path.stat().st_mtime)
        task = data.get("task") if isinstance(data.get("task"), dict) else {}
        query = compact(task.get("query"))
        case = case_index.get(query)
        signals = [s for s in (data.get("quality_signals") or []) if isinstance(s, dict)]
        package = {}
        budget_values = []
        for sig in signals:
            if "evidence_input_budget_chars" in sig:
                budget_values.append(sig.get("evidence_input_budget_chars"))
                package.update({k: v for k, v in sig.items() if k.startswith("evidence_")})

        sources = [s for s in (data.get("source_scores") or []) if isinstance(s, dict)]
        body_sources = {}
        meta_sources = 0
        for src in sources:
            url = str(src.get("url") or "")
            key = url or str(src.get("title") or "")
            text = source_text(src)
            has_body = bool(src.get("has_body"))
            if src.get("body_chars") or src.get("body_page_chars") or src.get("body_stored_chars"):
                meta_sources += 1
            if has_body and text:
                body_sources[key] = max(len(text), body_sources.get(key, 0))
            elif has_body:
                body_sources.setdefault(key, 0)

        chains = [e for e in (data.get("evidence_chains") or []) if isinstance(e, dict)]
        chain_sources = {}
        chain_source_rows = 0
        for chain in chains:
            for src in (chain.get("sources") or []):
                if not isinstance(src, dict):
                    continue
                chain_source_rows += 1
                url = str(src.get("url") or "")
                key = url or str(src.get("title") or "")
                text = source_text(src)
                has_body = bool(src.get("has_body"))
                if has_body and text:
                    chain_sources[key] = max(len(text), chain_sources.get(key, 0))

        fr = data.get("final_recommendation") if isinstance(data.get("final_recommendation"), dict) else {}
        citation_registry = fr.get("citation_sources")
        if not isinstance(citation_registry, dict):
            citation_registry = {}
        report = data.get("report") or ""
        token_usage = data.get("token_usage") or []
        total_tokens = 0
        for usage in token_usage:
            if isinstance(usage, dict):
                total_tokens += int(usage.get("total_tokens") or 0)

        sum_body = sum(body_sources.values())
        sum_chain_body = sum(chain_sources.values())
        package_stored = package.get("evidence_stored_chars")
        package_visible = package.get("evidence_visible_chars")

        rows.append({
            "path": str(path),
            "task_id": path.parent.name,
            "date": mtime.strftime("%Y-%m-%d"),
            "query_head": query[:60],
            "case_id": (case or {}).get("id"),
            "category": (case or {}).get("category"),
            "scene": (case or {}).get("scene"),
            "has_task": bool(task),
            "has_constraints": bool(task.get("constraints")),
            "has_search_results": bool(data.get("search_results")),
            "has_source_scores": bool(sources),
            "has_evidence_chains": bool(chains),
            "has_final_recommendation": bool(fr),
            "has_report": bool(report),
            "report_chars": len(report),
            "report_source_citations": report.count("[Source:"),
            "sources": len(sources),
            "sources_with_body_meta": meta_sources,
            "sources_with_body_text": len(body_sources),
            "sources_with_body_text_nonzero": sum(1 for v in body_sources.values() if v > 0),
            "body_chars_total": sum_body,
            "body_chars_max_source": max(body_sources.values(), default=0),
            "chain_rows": chain_source_rows,
            "chain_sources_with_body": len(chain_sources),
            "chain_body_chars_total": sum_chain_body,
            "package_stored_chars": package_stored,
            "package_visible_chars": package_visible,
            "package_full_included": package.get("evidence_full_included"),
            "package_sources_visible": package.get("evidence_sources_visible"),
            "package_sources_excerpted": package.get("evidence_sources_excerpted"),
            "package_omitted_chars": package.get("evidence_omitted_chars"),
            "budget_values": budget_values,
            "conflicts": len(data.get("conflicts") or []),
            "knowledge_gaps": len(data.get("knowledge_gaps") or []),
            "partial_failures": len(data.get("partial_failures") or []),
            "empty_sources": len(data.get("empty_sources") or []),
            "token_total": total_tokens,
            "winner": bool(fr.get("winner")),
            "ranked_options": len(fr.get("ranked_options") or []),
            "trade_offs": len(fr.get("trade_offs") or []),
            "unresolved_questions": len(fr.get("unresolved_questions") or []),
            "citation_registry_fields": len(citation_registry),
            "decision_status": fr.get("decision_status"),
            "confidence": fr.get("confidence"),
            "matched_formal_200": case is not None,
        })

    # ---------------- aggregate ----------------
    n = len(rows)
    summary = {
        "scanned": len(files),
        "loaded": n,
        "load_errors": load_errors,
        "dates": dict(sorted(Counter(r["date"] for r in rows).items())),
        "schema": {
            "has_task": sum(r["has_task"] for r in rows),
            "has_evidence_chains": sum(r["has_evidence_chains"] for r in rows),
            "has_final_recommendation": sum(r["has_final_recommendation"] for r in rows),
            "has_report": sum(r["has_report"] for r in rows),
            "has_search_results": sum(r["has_search_results"] for r in rows),
        },
        "matched_formal_200_rows": sum(r["matched_formal_200"] for r in rows),
        "source_totals": {
            "source_rows": sum(r["sources"] for r in rows),
            "source_rows_with_body_meta": sum(r["sources_with_body_meta"] for r in rows),
            "source_rows_with_body_text": sum(r["sources_with_body_text"] for r in rows),
            "chain_source_rows": sum(r["chain_rows"] for r in rows),
            "chain_rows_with_body": sum(r["chain_sources_with_body"] for r in rows),
        },
        "budgets": dict(Counter(v for r in rows for v in r["budget_values"])),
        "budgets_by_date": {},
        "body_coverage": {},
        "length_thresholds": {},
        "cases_200_coverage": {},
    }
    by_date_budget = defaultdict(Counter)
    for r in rows:
        for v in r["budget_values"]:
            by_date_budget[r["date"]][str(v)] += 1
    summary["budgets_by_date"] = {d: dict(c) for d, c in sorted(by_date_budget.items())}

    def bucket(key: str, src: str) -> dict:
        values = [r[key] for r in rows if r[key] is not None]
        if not values:
            return {"n": 0}
        values_sorted = sorted(values)
        return {
            "n": len(values),
            "min": values_sorted[0],
            "p25": values_sorted[len(values_sorted) // 4],
            "p50": statistics.median(values_sorted),
            "p75": values_sorted[(3 * len(values_sorted)) // 4],
            "p90": values_sorted[min(len(values_sorted) - 1, int(len(values_sorted) * 0.9))],
            "max": values_sorted[-1],
            "mean": round(statistics.mean(values_sorted), 1),
        }

    summary["body_coverage"] = {
        "sources_per_case": bucket("sources", ""),
        "sources_with_body_text_per_case": bucket("sources_with_body_text", ""),
        "cases_with_zero_body_sources": sum(1 for r in rows if r["sources_with_body_text"] == 0),
        "cases_with_ge1_body": sum(1 for r in rows if r["sources_with_body_text"] >= 1),
        "cases_with_ge3_body": sum(1 for r in rows if r["sources_with_body_text"] >= 3),
        "cases_with_ge5_body": sum(1 for r in rows if r["sources_with_body_text"] >= 5),
        "body_chars_total": bucket("body_chars_total", ""),
    }

    threshold_tables = {}
    for label, key in (("body_text_sum", "body_chars_total"),
                       ("package_stored_chars", "package_stored_chars")):
        table = {}
        for thr in THRESHOLDS:
            vals = [r[key] for r in rows if r[key] is not None]
            over = sum(1 for v in vals if v > thr)
            table[f">{thr}"] = {"count": over, "of": len(vals),
                                "pct": round(100.0 * over / len(vals), 1) if vals else 0.0}
        threshold_tables[label] = table
    summary["length_thresholds"] = threshold_tables

    # formal-200 coverage on the matched rows (one row per snapshot, not per case)
    matched = [r for r in rows if r["matched_formal_200"]]
    per_case = {}
    for r in matched:
        cid = r["case_id"]
        current = per_case.get(cid)
        if current is None or r["date"] > current["date"]:
            per_case[cid] = r
    summary["cases_200_coverage"] = {
        "formal_200_rows": len(matched),
        "distinct_formal_cases": len(per_case),
        "categories": dict(Counter(c["category"] for c in per_case.values())),
        "scenes": dict(Counter(c["scene"] for c in per_case.values())),
    }

    # B3 feasibility proxies over matched-200 distinct cases (latest snapshot each)
    b3 = {}
    for name, predicate in {
        "all_with_report_and_recommendation": lambda r: r["has_report"] and r["has_final_recommendation"],
        "with_body_ge1": lambda r: r["sources_with_body_text"] >= 1,
        "with_body_ge3": lambda r: r["sources_with_body_text"] >= 3,
        "with_body_chars_ge3000": lambda r: r["body_chars_total"] >= 3000,
        "with_body_chars_ge3000_and_ge3_sources": lambda r: (
            r["body_chars_total"] >= 3000 and r["sources_with_body_text"] >= 3),
        "with_citation_registry": lambda r: r["citation_registry_fields"] > 0,
        "with_citation_registry_and_body": lambda r: (
            r["citation_registry_fields"] > 0 and r["sources_with_body_text"] >= 1),
        "with_constraints": lambda r: r["has_constraints"],
        "with_conflicts": lambda r: r["conflicts"] > 0,
        "with_retrieval_gaps": lambda r: r["empty_sources"] > 0 or r["partial_failures"] > 0,
        "with_ranked_options_ge2": lambda r: r["ranked_options"] >= 2,
        "with_trade_offs_ge3": lambda r: r["trade_offs"] >= 3,
        "with_conflicts_and_body": lambda r: r["conflicts"] > 0 and r["sources_with_body_text"] >= 1,
        "with_gaps_and_body": lambda r: (
            (r["empty_sources"] > 0 or r["partial_failures"] > 0) and r["sources_with_body_text"] >= 1),
    }.items():
        hit = [r for r in per_case.values() if predicate(r)]
        b3[name] = {"count": len(hit), "of": len(per_case)}
    summary["b3_feasibility"] = b3

    # full-scan B3 proxy (all snapshots, not only matched 200)
    all_b3 = {}
    for name, predicate in {
        "all_with_report_and_recommendation": lambda r: r["has_report"] and r["has_final_recommendation"],
        "with_body_ge3_and_body_chars_ge3000": lambda r: (
            r["sources_with_body_text"] >= 3 and r["body_chars_total"] >= 3000),
        "with_citation_registry_and_body": lambda r: (
            r["citation_registry_fields"] > 0 and r["sources_with_body_text"] >= 1),
    }.items():
        all_b3[name] = {"count": sum(1 for r in rows if predicate(r)), "of": n}
    summary["b3_feasibility_all_snapshots"] = all_b3

    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps({"summary": summary, "rows": rows}, ensure_ascii=False, indent=1),
                        encoding="utf-8")

    # ---------------- printed ASCII summary ----------------
    print(json.dumps(summary, ensure_ascii=True, indent=1))


if __name__ == "__main__":
    main()
