"""B0 feasibility checks: 30-snapshot spot check, B2 offline replay validation, B3 pools.

Read-only. Outputs JSON to docs/increment/scratch/b0_feasibility.json and an ASCII
summary. Uses the repo's own package builder to check that an archived snapshot can
reproduce the evidence package the original synthesis/self-review consumed.
"""
from __future__ import annotations

import json
import statistics
from collections import Counter, defaultdict
from pathlib import Path

OUTPUTS = Path(r"D:\deepchoice-data\outputs")
CASES_FILE = Path("benchmarks/cases_formal_200.json")
AUDIT_JSON = Path("docs/increment/scratch/b0_snapshot_audit.json")
OUT_JSON = Path("docs/increment/scratch/b0_feasibility.json")


def compact(value) -> str:
    return " ".join(str(value or "").split())


def load_case_index() -> dict[str, dict]:
    data = json.loads(CASES_FILE.read_text(encoding="utf-8"))
    return {compact(c["task"]["query"]): c for c in data["cases"]}


def source_text(src: dict) -> str:
    for key in ("content", "body", "snippet"):
        value = src.get(key)
        if isinstance(value, str) and value.strip():
            return compact(value)
    return ""


def main() -> None:
    audit = json.loads(AUDIT_JSON.read_text(encoding="utf-8"))
    rows = audit["rows"]
    case_index = load_case_index()

    # latest snapshot per formal case (rows already carry matched case / date)
    matched = [r for r in rows if r.get("matched_formal_200")]
    per_case: dict[str, dict] = {}
    for row in matched:
        cid = row["case_id"]
        cur = per_case.get(cid)
        if cur is None or row["date"] > cur["date"]:
            per_case[cid] = row

    def thresholds(values: list[int]) -> dict:
        vals = [v for v in values if v is not None]
        out = {"n": len(vals)}
        for thr in (12_000, 24_000, 32_000, 48_000):
            over = sum(1 for v in vals if v > thr)
            out[f">{thr}"] = f"{over}/{len(vals)} ({100.0 * over / len(vals):.1f}%)" if vals else "0/0"
        return out

    formal_body = [r["body_chars_total"] for r in per_case.values()]
    formal_pkg = [r["package_stored_chars"] for r in per_case.values() if r["package_stored_chars"] is not None]
    summary: dict = {
        "formal_200_distinct": len(per_case),
        "formal_body_chars_total_thresholds": thresholds(formal_body),
        "formal_package_stored_chars_thresholds": thresholds(formal_pkg),
        "formal_body_chars_total": {
            "p50": statistics.median(formal_body),
            "min": min(formal_body),
            "max": max(formal_body),
        },
    }

    # ---- 30-row deterministic spot check (30 distinct formal cases, all 12 cats) ----
    by_category: dict[str, list[dict]] = defaultdict(list)
    for row in per_case.values():
        by_category[row["category"]].append(row)
    sample = []
    cats = sorted(by_category)
    qi = iter(range(0, 30))
    while len(sample) < 30:
        for cat in cats:
            if len(sample) >= 30:
                break
            bucket = sorted(by_category[cat], key=lambda r: r["case_id"])
            idx = len(sample) % len(bucket)
            sample.append(bucket[idx])
    sample = sample[:30]
    sample_rows = []
    for row in sample:
        sample_rows.append({
            "case_id": row["case_id"],
            "category": row["category"],
            "scene": row["scene"],
            "date": row["date"],
            "sources": row["sources"],
            "sources_with_body": row["sources_with_body_text"],
            "body_chars_total": row["body_chars_total"],
            "package_stored_chars": row["package_stored_chars"],
            "package_budget": row["budget_values"],
            "evidence_chains": len(row.get("budget_values") or []) and row["chain_rows"] or row["chain_rows"],
            "has_report": row["has_report"],
            "has_final_recommendation": row["has_final_recommendation"],
            "citation_registry_fields": row["citation_registry_fields"],
            "conflicts": row["conflicts"],
            "ranked_options": row["ranked_options"],
        })
    summary["spot_check_30"] = sample_rows

    # ---- detailed per-snapshot scan for the latest formal-200 snapshot each ----
    detail = {"body_truncation": Counter(), "citation_registry": Counter(),
              "conflict_rows": {"with_conflicts": 0}, "error_type_pools": {}}
    for cid, row in sorted(per_case.items()):
        path = Path(row["path"])
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        sources = [s for s in (data.get("source_scores") or []) if isinstance(s, dict)]
        body_sources = [s for s in sources if s.get("has_body") and source_text(s)]
        detail["body_truncation"]["cases"] += 1
        detail["body_truncation"]["body_sources"] += len(body_sources)
        detail["body_truncation"]["stored_truncated"] += sum(
            1 for s in body_sources if s.get("body_stored_truncated"))
        detail["body_truncation"]["page_truncated"] += sum(
            1 for s in body_sources if s.get("body_page_truncated"))
        detail["body_truncation"]["page_unknown"] += sum(
            1 for s in body_sources if not s.get("body_page_chars"))
        fr = data.get("final_recommendation") if isinstance(data.get("final_recommendation"), dict) else {}
        reg = fr.get("citation_sources")
        if isinstance(reg, dict) and reg:
            detail["citation_registry"]["cases_with_registry"] += 1
            detail["citation_registry"]["fields_total"] += len(reg)
            resolved = sum(1 for v in reg.values() if v)
            detail["citation_registry"]["fields_resolved"] += resolved
            detail["citation_registry"]["fields_unresolved"] += len(reg) - resolved
        else:
            detail["citation_registry"]["cases_without_registry"] += 1
        if data.get("conflicts"):
            detail["conflict_rows"]["with_conflicts"] += 1
        detail["conflict_rows"]["total"] = detail["conflict_rows"].get("total", 0) + 1
    summary["detail_200"] = {k: dict(v) if isinstance(v, Counter) else v
                             for k, v in detail.items()}

    # ---- B2 replay validation: rebuild the evidence package at the recorded budget ----
    try:
        from deepchoice.agents.conclusion_synthesizer import build_source_registry
        from deepchoice.utils.candidate_identity import (
            evidence_focus_terms_for_state, shared_evidence_package)
    except Exception as exc:  # noqa: BLE001
        summary["replay_validation"] = {"import_error": repr(exc)}
    else:
        # pick 12 spread over dates / budgets
        candidates = sorted(per_case.values(), key=lambda r: (r["date"], r["case_id"]))
        picks = candidates[:: max(1, len(candidates) // 12)][:12]
        checks = []
        for row in picks:
            try:
                data = json.loads(Path(row["path"]).read_text(encoding="utf-8"))
            except Exception:
                continue
            signals = [s for s in (data.get("quality_signals") or []) if isinstance(s, dict)]
            synth = next((s for s in signals if s.get("agent") == "conclusion_synthesizer"), None)
            reviewer = next((s for s in signals if s.get("agent") == "self_reviewer"), None)
            ref = synth or reviewer
            if not ref or "evidence_input_budget_chars" not in ref:
                continue
            budget = int(ref["evidence_input_budget_chars"])
            chains = data.get("evidence_chains") or []
            registry = build_source_registry(chains)
            package = shared_evidence_package(
                registry["entries"], focus_terms=evidence_focus_terms_for_state(data),
                budget_chars=budget)
            recorded = {
                "budget": budget,
                "stored_chars": ref.get("evidence_stored_chars"),
                "visible_chars": ref.get("evidence_visible_chars"),
                "full_included": ref.get("evidence_full_included"),
                "sources_visible": ref.get("evidence_sources_visible"),
            }
            rebuilt = {
                "budget": package["budget_chars"],
                "stored_chars": package["total_stored_chars"],
                "visible_chars": package["visible_chars"],
                "full_included": package["full_included"],
                "sources_visible": package["sources"],
            }
            checks.append({
                "case_id": row["case_id"], "date": row["date"],
                "recorded": recorded, "rebuilt": rebuilt,
                "match_stored": recorded["stored_chars"] == rebuilt["stored_chars"],
                "match_visible": recorded["visible_chars"] == rebuilt["visible_chars"],
                "match_full": recorded["full_included"] == rebuilt["full_included"],
            })
        matched_all = bool(checks) and all(
            c["match_stored"] and c["match_visible"] and c["match_full"] for c in checks)
        summary["replay_validation"] = {
            "checked": len(checks),
            "all_match": matched_all,
            "checked_rows": checks,
        }

    OUT_JSON.write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8")
    printable = {k: v for k, v in summary.items() if k != "spot_check_30"}
    print(json.dumps(printable, ensure_ascii=True, indent=1)[:12000])


if __name__ == "__main__":
    main()
