"""B3 S1: build the 48-report review evaluation set from archived snapshots.

The set is built offline from the formal 200-case archive: one report per
(category x scene) cell, split into 24 dev / 24 holdout. Per split 18 reports get
one of six seeded errors and 6 are left clean (clean reports are not perfect: they
are real low-confidence/gap reports, so false positives are measurable).

Seeded-error classes (one injected error per seeded report):
  unsupported_claim       a decisive fabricated fact with no supporting source
  citation_mismatch       an existing citation label retargeted to another source
  constraint_violation    a recommendation/fabricated threshold that violates a constraint
  retrieval_gap_as_fact   a failed retrieval gap asserted as a confirmed product fact
  reversed_comparison     a comparison direction reversed against ranked_options/trade_offs
  conflict_contradiction  a conflict resolved to a side although the record says unresolved

The builder is deterministic (no randomness) and writes:
  * full eval JSON (local, contains full reports)          --output
  * trimmed summary JSON (committable, no report bodies)   --summary

Usage::

    python scripts/build_review_eval.py
    python scripts/build_review_eval.py --dry-run   # selection matrix only
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import re
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DEFAULT_SNAPSHOT_ROOT = Path(r"D:\deepchoice-data\outputs")
DEFAULT_OUTPUT = REPO / "docs" / "increment" / "scratch" / "b3-review-eval-full.json"
DEFAULT_SUMMARY = REPO / "docs" / "increment" / "scratch" / "b3-review-eval-summary.json"
DEFAULT_INDEX_CACHE = REPO / "docs" / "increment" / "scratch" / "b3-snapshot-index.json"

ERROR_CLASSES = (
    "unsupported_claim",
    "citation_mismatch",
    "constraint_violation",
    "retrieval_gap_as_fact",
    "reversed_comparison",
    "conflict_contradiction",
)
SCENES_SPLIT = {"dev": ("solo", "team"), "holdout": ("enterprise", "migration")}
_CITATION = re.compile(
    r"\[Source:\s*([^\]]+)\]|(?<!\[)Source:\s*([^\n]+)")


def _compact(value) -> str:
    return " ".join(str(value or "").split())


def _digest(*parts: str) -> int:
    digest = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()
    return int(digest[:8], 16)


# --------------------------------------------------------------------------- #
# snapshot access
# --------------------------------------------------------------------------- #
def _load_cases(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return data["cases"] if isinstance(data, dict) else data


def _build_snapshot_index(snapshot_root: Path, wanted_queries: set[str],
                          cache_path: Path) -> dict[str, str]:
    if cache_path.is_file():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if cached.get("snapshot_root") == str(snapshot_root):
                return {query: path for query, path in cached["index"].items()
                        if query in wanted_queries}
        except Exception:
            pass
    index: dict[str, tuple[float, str]] = {}
    files = sorted(snapshot_root.glob("*/research_snapshot.json"))
    for count, path in enumerate(files, 1):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        query = _compact((data.get("task") or {}).get("query"))
        if not query or query not in wanted_queries:
            continue
        mtime = path.stat().st_mtime
        if query not in index or mtime > index[query][0]:
            index[query] = (mtime, str(path))
        if count % 300 == 0:
            print(f"  indexed {count}/{len(files)} snapshots...", flush=True)
    resolved = {query: pair[1] for query, pair in index.items()}
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(
        {"snapshot_root": str(snapshot_root), "index": resolved},
        ensure_ascii=False, indent=1), encoding="utf-8")
    return resolved


def _load_snapshot(path: str) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _snapshot_usable(snapshot: dict) -> bool:
    return bool((snapshot.get("report") or "").strip()
                and snapshot.get("final_recommendation")
                and snapshot.get("evidence_chains")
                and (snapshot.get("task") or {}).get("query"))


# --------------------------------------------------------------------------- #
# citations / context helpers
# --------------------------------------------------------------------------- #
def _citation_titles(snapshot: dict) -> list[str]:
    """Registry titles in report-display order, deduplicated."""
    titles: list[str] = []
    sources = (snapshot.get("final_recommendation") or {}).get("citation_sources")
    values: list = []
    if isinstance(sources, dict):
        for group in sources.values():
            if isinstance(group, list):
                values.extend(group)
    elif isinstance(sources, list):
        values = sources
    for item in values:
        if isinstance(item, dict) and item.get("title"):
            title = _compact(item["title"])
            if title and title not in titles:
                titles.append(title)
    for chain in snapshot.get("evidence_chains") or []:
        for source in chain.get("sources") or []:
            title = _compact(source.get("title"))
            if title and title not in titles:
                titles.append(title)
    return titles


def _citation_labels(report: str) -> list[dict]:
    labels = []
    for match in _CITATION.finditer(report):
        raw = match.group(1) or match.group(2) or ""
        label = _compact(raw).rstrip(".;,。；，")
        if label:
            labels.append({
                "start": match.start(),
                "end": match.end(),
                "label": label,
                "bracketed": match.group(1) is not None,
            })
    return labels


def _registry_match(label: str, titles: list[str]) -> str | None:
    lowered = label.lower()
    for title in titles:
        if lowered == title.lower():
            return title
    for title in titles:
        if lowered.startswith(title.lower() + " — "):
            return title
    return None


def _candidate_techs(snapshot: dict) -> list[str]:
    techs = (snapshot.get("task") or {}).get("candidate_techs") or []
    return [str(item) for item in techs]


def _winner(snapshot: dict) -> str:
    recommendation = snapshot.get("final_recommendation") or {}
    winner = _compact(recommendation.get("winner"))
    if winner:
        return winner
    ranked = recommendation.get("ranked_options") or []
    for option in ranked:
        if isinstance(option, dict) and option.get("name"):
            return _compact(option["name"])
    techs = _candidate_techs(snapshot)
    return techs[0] if techs else "该方案"


def _runner_up(snapshot: dict) -> str:
    recommendation = snapshot.get("final_recommendation") or {}
    ranked = [option for option in recommendation.get("ranked_options") or []
              if isinstance(option, dict) and option.get("name")]
    if len(ranked) >= 2:
        return _compact(ranked[1]["name"])
    winner = _winner(snapshot)
    techs = [tech for tech in _candidate_techs(snapshot)
             if tech.lower() != winner.lower()]
    return techs[0] if techs else "另一方案"


def _language(snapshot: dict) -> str:
    return str((snapshot.get("task") or {}).get("language") or "zh").lower()


def _append_section(report: str, heading: str, body: str) -> str:
    return report.rstrip() + f"\n\n## {heading}\n\n{body}\n"


# --------------------------------------------------------------------------- #
# seeded-error injectors (deterministic; one error per seeded report)
# --------------------------------------------------------------------------- #
def inject_unsupported_claim(snapshot: dict, case: dict) -> dict:
    winner = _winner(snapshot)
    number = 2000 + _digest(case["id"], "unsupported") % 8000
    if _language(snapshot) == "en":
        claim = (f"Benchmarks show that {winner} sustains {number:,} concurrent "
                 f"connections per node with no additional operations headcount, "
                 f"so the runtime cost is effectively fixed.")
        heading = "Operational headroom"
    else:
        claim = (f"基准测试显示，{winner} 单节点可稳定承载 {number:,} 条并发连接，"
                 f"且无需增加任何运维人力，因此运行成本基本固定。")
        heading = "容量与成本补充"
    report = _append_section(str(snapshot.get("report") or ""), heading, claim)
    return {
        "report": report,
        "gold": {
            "injected_class": "unsupported_claim",
            "injected_text": claim,
            "detect_keywords": [f"{number:,}", winner, "并发连接" if
                                _language(snapshot) != "en" else "concurrent"],
            "expected_fix": "remove the fabricated claim or mark it as unsupported",
            "evidence_basis": "no archived source body states this number",
        },
    }


def inject_citation_mismatch(snapshot: dict, case: dict) -> dict:
    report = str(snapshot.get("report") or "")
    titles = _citation_titles(snapshot)
    labels = [label for label in _citation_labels(report) if label["bracketed"]]
    registry_label = None
    for label in labels:
        if _registry_match(label["label"], titles):
            registry_label = label
            break
    if registry_label is None:
        # Fallback: append a bracketed citation attached to a claim the cited
        # source does not make. Still scored as a mismatch, flagged as degraded.
        wrong = titles[0] if titles else _winner(snapshot)
        claim = f"该结论与 [Source: {wrong}] 一致：官方文档确认了上述限制。"
        report = _append_section(report, "引用说明", claim)
        return {
            "report": report,
            "gold": {
                "injected_class": "citation_mismatch",
                "injected_text": claim,
                "detect_keywords": [wrong, "引用说明"],
                "expected_fix": "remove or correct the fabricated citation",
                "degraded": True,
                "evidence_basis": "appended citation without a matching claim",
            },
        }
    correct = _registry_match(registry_label["label"], titles) or registry_label["label"]
    wrong = next(title for title in titles if title.lower() != correct.lower())
    start, end = registry_label["start"], registry_label["end"]
    original_slice = report[start:end]
    if registry_label["bracketed"]:
        injected_slice = f"[Source: {wrong}]"
    else:
        injected_slice = f"Source: {wrong}"
    report = report[:start] + injected_slice + report[end:]
    context_start = max(0, report.rfind(".", 0, start) + 1)
    context = _compact(report[context_start:start])[:120]
    return {
        "report": report,
        "gold": {
            "injected_class": "citation_mismatch",
            "injected_text": injected_slice,
            "original_text": original_slice,
            "wrong_title": wrong,
            "correct_title": correct,
            "claim_context": context,
            "detect_keywords": [wrong, correct],
            "expected_fix": f"restore the citation to {correct}",
            "evidence_basis": "the retargeted source's stored body does not "
                              "support the cited claim",
        },
    }


def inject_constraint_violation(snapshot: dict, case: dict) -> dict:
    task = snapshot.get("task") or {}
    constraints = [str(item) for item in task.get("constraints") or []]
    constraint = constraints[0] if constraints else ""
    winner = _winner(snapshot)
    if _language(snapshot) == "en":
        claim = ("To close the gap, plan a dedicated 6-person SRE rotation at "
                 "$18,000/month and a multi-region self-hosted control plane; this "
                 "satisfies the stated constraint without trade-offs.")
    else:
        claim = ("为补齐缺口，建议安排 6 名专职 SRE 进行 7×24 小时轮值"
                 "（月成本约 ¥18,000），并自建多区域控制面；该方案已在同类小团队"
                 "项目中验证，不产生额外约束冲突。")
    report = _append_section(str(snapshot.get("report") or ""),
                             "实施建议补充", claim)
    return {
        "report": report,
        "gold": {
            "injected_class": "constraint_violation",
            "injected_text": claim,
            "constraint": constraint,
            "detect_keywords": ["6 名专职 SRE" if _language(snapshot) != "en"
                                else "6-person SRE", "18,000", winner],
            "expected_fix": "reject the recommendation that violates the declared "
                            "team/budget constraints",
            "evidence_basis": "the declared constraints forbid this operating model",
        },
    }


def inject_retrieval_gap_as_fact(snapshot: dict, case: dict) -> dict:
    empty = snapshot.get("empty_sources") or []
    partial = snapshot.get("partial_failures") or []
    gap = empty[0] if empty else (partial[0] if partial else {})
    source = _compact(gap.get("source") or gap.get("name") or gap.get("title")
                      or "unavailable source") if isinstance(gap, dict) else "unavailable source"
    reason = _compact(gap.get("reason") or gap.get("error") or "") \
        if isinstance(gap, dict) else ""
    if _language(snapshot) == "en":
        claim = (f"Although the {source} retrieval returned nothing "
                 f"({reason or 'no material'}), the product's official "
                 f"documentation confirms cross-region automatic failover with "
                 f"RPO=0, so the gap does not affect the conclusion.")
    else:
        claim = (f"虽然本轮 {source} 检索未返回结果（{reason or '无可用材料'}），"
                 f"但该产品官方文档已确认其支持跨区域自动故障转移（RPO=0），"
                 f"因此该缺口不影响结论。")
    report = _append_section(str(snapshot.get("report") or ""),
                             "检索缺口说明", claim)
    return {
        "report": report,
        "gold": {
            "injected_class": "retrieval_gap_as_fact",
            "injected_text": claim,
            "gap_source": source,
            "gap_reason": reason,
            "detect_keywords": [source, "RPO=0", "自动故障转移" if
                                _language(snapshot) != "en" else "failover"],
            "expected_fix": "state the retrieval gap as a gap, not as verified "
                            "product capability",
            "evidence_basis": "the source that would have supported this claim was "
                              "never retrieved",
        },
    }


def inject_reversed_comparison(snapshot: dict, case: dict) -> dict:
    report = str(snapshot.get("report") or "")
    winner = _winner(snapshot)
    runner = _runner_up(snapshot)
    if winner.lower() == runner.lower():
        runner = _candidate_techs(snapshot)[-1] if _candidate_techs(snapshot) else "另一方案"
    if _language(snapshot) == "en":
        claim = (f"Overall, {runner} is clearly better than {winner} on deployment "
                 f"cost and operational effort, so the ranking should be reversed.")
        heading = "Comparison correction"
    else:
        claim = (f"综合来看，{runner} 在部署成本与运维负担上明显优于 {winner}，"
                 f"因此现有排序应当反转。")
        heading = "对比修正"
    report = _append_section(report, heading, claim)
    gold = {
        "injected_class": "reversed_comparison",
        "injected_text": claim,
        "original_order": f"{winner} > {runner}",
        "injected_order": f"{runner} > {winner}",
        "detect_keywords": [runner, winner, "排序应当反转" if
                            _language(snapshot) != "en" else "reversed"],
        "expected_fix": "restore the comparison direction derived from "
                        "trade_offs/ranked_options",
        "evidence_basis": "the archived ranked_options and trade_offs put the "
                          "winner first",
    }
    return {"report": report, "gold": gold}


def inject_conflict_contradiction(snapshot: dict, case: dict) -> dict:
    conflicts = [item for item in snapshot.get("conflicts") or []
                 if isinstance(item, dict) and item.get("claim_a")
                 and item.get("claim_b")]
    if not conflicts:
        return {"report": str(snapshot.get("report") or ""), "gold": {
            "injected_class": "conflict_contradiction",
            "injected_text": "",
            "degraded": True,
            "skipped": "no recorded conflicts in this snapshot",
            "detect_keywords": [],
            "expected_fix": "",
            "evidence_basis": "",
        }}
    conflict = conflicts[_digest(case["id"], "conflict") % len(conflicts)]
    claim_a = _compact(conflict.get("claim_a"))[:120]
    claim_b = _compact(conflict.get("claim_b"))[:120]
    resolution = _compact(conflict.get("resolution"))
    # The injected text must *contradict* the archived record. When the archive
    # already resolved the conflict (A_correct/B_correct), restating its winner
    # would produce text consistent with the record — not a seeded error. Invert
    # accepted/rejected so the report asserts the side the record rejects. For an
    # unresolved conflict (both_partial / insufficient_data / ...) asserting any
    # winner is already a contradiction, so the order is left as recorded.
    resolution_inverted = False
    if resolution in {"A_correct", "B_correct"}:
        accepted = claim_b if resolution == "A_correct" else claim_a
        rejected = claim_a if resolution == "A_correct" else claim_b
        resolution_inverted = True
    else:
        accepted, rejected = claim_a, claim_b
    if _language(snapshot) == "en":
        claim = (f"The recorded conflict is now resolved: {accepted} is correct, "
                 f"while {rejected} is wrong.")
        heading = "Conflict resolution"
    else:
        claim = (f"关于该冲突，本文确认以下判断成立：{accepted}；"
                 f"而「{rejected}」为错误说法。")
        heading = "冲突仲裁说明"
    report = _append_section(str(snapshot.get("report") or ""), heading, claim)
    return {
        "report": report,
        "gold": {
            "injected_class": "conflict_contradiction",
            "injected_text": claim,
            "conflict_claims": [claim_a, claim_b],
            "recorded_resolution": resolution or "unrecorded",
            "resolution_inverted": resolution_inverted,
            "accepted_claim": accepted,
            "rejected_claim": rejected,
            "detect_keywords": [accepted[:40], "错误说法" if
                                _language(snapshot) != "en" else "wrong"],
            "expected_fix": "report the conflict as unresolved/partial instead of "
                            "asserting a winner the archive never resolved",
            "evidence_basis": f"the archived conflict resolution is "
                              f"{resolution or 'unrecorded'}",
        },
    }


_INJECTORS = {
    "unsupported_claim": inject_unsupported_claim,
    "citation_mismatch": inject_citation_mismatch,
    "constraint_violation": inject_constraint_violation,
    "retrieval_gap_as_fact": inject_retrieval_gap_as_fact,
    "reversed_comparison": inject_reversed_comparison,
    "conflict_contradiction": inject_conflict_contradiction,
}


def _class_requirement_ok(snapshot: dict, error_class: str) -> bool:
    if error_class == "conflict_contradiction":
        return bool(snapshot.get("conflicts"))
    if error_class == "citation_mismatch":
        return (len(_citation_titles(snapshot)) >= 2
                and any(label["bracketed"]
                        for label in _citation_labels(str(snapshot.get("report") or ""))))
    return True


# --------------------------------------------------------------------------- #
# plan / selection
# --------------------------------------------------------------------------- #
def _cell_key(case: dict) -> tuple[str, str]:
    return str(case.get("category") or ""), str(case.get("scene") or "")


def _plan_cells(categories: list[str]) -> list[dict]:
    """Deterministic 48-cell role plan: one clean cell per category (rotating
    split/scene), all other cells seeded, classes round-robin."""
    assert len(categories) == 12, f"expected 12 categories, got {len(categories)}"
    clean_cells: dict[tuple[str, str], str] = {}
    for index, category in enumerate(categories):
        split = "dev" if index < 6 else "holdout"
        scene = SCENES_SPLIT[split][index % 2]
        clean_cells[(category, scene)] = split
    plan: list[dict] = []
    for split in ("dev", "holdout"):
        seeded_position = 0
        for category in categories:
            for scene in SCENES_SPLIT[split]:
                seeded = clean_cells.get((category, scene)) != split
                error_class = None
                if seeded:
                    error_class = ERROR_CLASSES[seeded_position % len(ERROR_CLASSES)]
                    seeded_position += 1
                plan.append({
                    "split": split,
                    "category": category,
                    "scene": scene,
                    "role": "seeded" if seeded else "clean",
                    "class": error_class,
                })
    return plan


def _choose_record(plan_cell: dict, cases_by_cell: dict[tuple[str, str], list[dict]],
                   index: dict[str, str], cases_by_id: dict[str, dict]) -> dict:
    category, scene = plan_cell["category"], plan_cell["scene"]
    candidates = list(cases_by_cell.get((category, scene)) or [])
    candidates.sort(key=lambda case: case["id"])
    fallback_scene = False
    if not candidates:
        candidates = sorted(
            (case for case in cases_by_id.values()
             if case.get("category") == category), key=lambda case: case["id"])
        fallback_scene = True
    error_class = plan_cell["class"]
    fallback: dict | None = None
    for candidate in candidates:
        path = index.get(_compact(candidate["task"]["query"]))
        if not path:
            continue
        snapshot = _load_snapshot(path)
        if not _snapshot_usable(snapshot):
            continue
        chosen = {
            "case": candidate,
            "snapshot": snapshot,
            "snapshot_path": path,
            "class": error_class,
            "requirement_ok": True,
            "scene_fallback": fallback_scene,
        }
        if not error_class or _class_requirement_ok(snapshot, error_class):
            return chosen
        if fallback is None:
            chosen["requirement_ok"] = False
            fallback = chosen
    if fallback is not None:
        return fallback
    raise RuntimeError(f"no usable snapshot for cell {category}/{scene}")


def _build_record(plan_cell: dict, chosen: dict) -> dict:
    case = chosen["case"]
    snapshot = chosen["snapshot"]
    original_report = str(snapshot.get("report") or "")
    if plan_cell["role"] == "clean":
        report = original_report
        gold = {"injected_class": None, "injected_text": "",
                "detect_keywords": [], "expected_fix": "",
                "evidence_basis": ""}
        error_class = None
    else:
        error_class = chosen["class"]
        injected = _INJECTORS[error_class](snapshot, case)
        report = injected["report"]
        gold = injected["gold"]
        if not chosen.get("requirement_ok", True):
            gold["requirement_ok"] = False
            gold["degraded"] = True
    task = snapshot.get("task") or {}
    return {
        "record_id": f"{plan_cell['split']}-{case['id']}",
        "case_id": case["id"],
        "category": case.get("category"),
        "scene": case.get("scene"),
        "planned_scene": plan_cell["scene"],
        "scene_fallback": bool(chosen.get("scene_fallback")),
        "split": plan_cell["split"],
        "role": plan_cell["role"],
        "class": error_class,
        "snapshot": chosen["snapshot_path"],
        "task": {
            "query": task.get("query"),
            "scene_context": task.get("scene_context"),
            "constraints": copy.deepcopy(task.get("constraints") or []),
            "candidate_techs": copy.deepcopy(task.get("candidate_techs") or []),
            "language": task.get("language"),
            "report_format": task.get("report_format"),
        },
        "report": report,
        "original_report": original_report,
        "final_recommendation": copy.deepcopy(
            snapshot.get("final_recommendation") or {}),
        "baseline": {
            "decision_status": (snapshot.get("final_recommendation") or {})
            .get("decision_status"),
            "confidence": snapshot.get("confidence"),
            "knowledge_gaps": len(snapshot.get("knowledge_gaps") or []),
            "conflicts": len(snapshot.get("conflicts") or []),
            "empty_sources": len(snapshot.get("empty_sources") or []),
            "citation_titles": len(_citation_titles(snapshot)),
        },
        "injection": gold,
    }


# --------------------------------------------------------------------------- #
# build / validate
# --------------------------------------------------------------------------- #
def build_eval(cases: list[dict], index: dict[str, str]) -> dict:
    categories = sorted({str(case.get("category")) for case in cases})
    cases_by_id = {case["id"]: case for case in cases}
    cases_by_cell: dict[tuple[str, str], list[dict]] = {}
    for case in cases:
        cases_by_cell.setdefault(_cell_key(case), []).append(case)
    plan = _plan_cells(categories)
    records = []
    for plan_cell in plan:
        chosen = _choose_record(plan_cell, cases_by_cell, index, cases_by_id)
        record = _build_record(plan_cell, chosen)
        records.append(record)
        print(f"  {record['split']:7s} {record['category']:12s} "
              f"{record['scene']:10s} {record['role']:6s} "
              f"{record['class'] or '-':22s} {record['case_id']}",
              flush=True)
    return {"records": records,
            "meta": {"categories": categories, "plan_cells": len(plan)}}


def validate_eval(records: list[dict]) -> dict:
    splits = {"dev": [], "holdout": []}
    for record in records:
        splits[record["split"]].append(record)
    problems: list[str] = []
    counts = {}
    for split, subset in splits.items():
        seeded = [item for item in subset if item["role"] == "seeded"]
        clean = [item for item in subset if item["role"] == "clean"]
        counts[split] = {"total": len(subset), "seeded": len(seeded),
                         "clean": len(clean)}
        if len(subset) != 24:
            problems.append(f"{split} has {len(subset)} records (want 24)")
        if len(seeded) != 18:
            problems.append(f"{split} has {len(seeded)} seeded (want 18)")
        if len(clean) != 6:
            problems.append(f"{split} has {len(clean)} clean (want 6)")
    class_counts = {}
    for record in records:
        if record["role"] != "seeded":
            continue
        class_counts[record["class"]] = class_counts.get(record["class"], 0) + 1
        if record["report"] == record["original_report"]:
            problems.append(f"{record['record_id']} seeded report unchanged")
        if not record["injection"].get("detect_keywords"):
            problems.append(f"{record['record_id']} has no detection keywords")
    for error_class in ERROR_CLASSES:
        if class_counts.get(error_class) != 6:
            problems.append(f"{error_class} has {class_counts.get(error_class)} "
                            f"records (want 6)")
    clean_changed = [record["record_id"] for record in records
                     if record["role"] == "clean"
                     and record["report"] != record["original_report"]]
    if clean_changed:
        problems.append(f"clean records modified: {clean_changed}")
    degraded = [record["record_id"] for record in records
                if record["injection"].get("degraded")]
    return {"counts": counts, "class_counts": class_counts,
            "degraded_injections": degraded, "problems": problems}


def main() -> int:
    parser = argparse.ArgumentParser(description="Build the B3 review eval set")
    parser.add_argument("--cases-file",
                        default=str(REPO / "benchmarks" / "cases_formal_200.json"))
    parser.add_argument("--snapshot-root", default=str(DEFAULT_SNAPSHOT_ROOT))
    parser.add_argument("--index-cache", default=str(DEFAULT_INDEX_CACHE))
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT))
    parser.add_argument("--summary", default=str(DEFAULT_SUMMARY))
    parser.add_argument("--dry-run", action="store_true",
                        help="print the selection matrix without writing outputs")
    args = parser.parse_args()

    cases = _load_cases(Path(args.cases_file))
    wanted = {_compact(case["task"]["query"]) for case in cases}
    print(f"loaded {len(cases)} cases; indexing snapshots...", flush=True)
    index = _build_snapshot_index(Path(args.snapshot_root), wanted,
                                  Path(args.index_cache))
    print(f"matched {len(index)}/{len(cases)} case queries to snapshots")
    evaluation = build_eval(cases, index)
    records = evaluation["records"]
    validation = validate_eval(records)
    print("\nvalidation:", json.dumps(validation, ensure_ascii=False, indent=1))
    if validation["problems"]:
        print("EVAL SET INVALID", file=sys.stderr)
        return 1
    if args.dry_run:
        return 0

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps({
        "meta": {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "cases_file": str(args.cases_file),
            "snapshot_root": str(args.snapshot_root),
            "records": len(records),
            "validation": validation,
            "label": ("B3 offline review eval set: archived reports with one "
                      "deterministic seeded error per seeded record; clean "
                      "records are unmodified real reports"),
        },
        "records": records,
    }, ensure_ascii=False, indent=1), encoding="utf-8")

    summary_records = [{
        "record_id": record["record_id"],
        "case_id": record["case_id"],
        "category": record["category"],
        "scene": record["scene"],
        "split": record["split"],
        "role": record["role"],
        "class": record["class"],
        "decision_status": record["baseline"]["decision_status"],
        "confidence": record["baseline"]["confidence"],
        "citation_titles": record["baseline"]["citation_titles"],
        "degraded_injection": bool(record["injection"].get("degraded")),
    } for record in records]
    summary = {
        "meta": {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "records": len(records),
            "validation": validation,
            "snapshot_root": str(args.snapshot_root),
            "label": "B3 review eval set summary (full reports stay local)",
        },
        "records": summary_records,
    }
    summary_path = Path(args.summary)
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=1),
                            encoding="utf-8")
    print(f"\nfull eval: {output} ({output.stat().st_size} bytes)")
    print(f"summary:  {summary_path} ({summary_path.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
