"""B2 offline evidence-budget replay.

Rebuilds the shared evidence package from an archived ``research_snapshot.json``
at several character budgets and re-runs synthesis + report + self-review from the
fixed pre-synthesis state. No retrieval happens: the archived evidence is the
only input, so differences between budget tiers come from the evidence package,
not from retrieval variance.

Safety: this is a **dry run by default**. It builds each package and records
coverage metrics without calling a model. Pass ``--live`` to actually re-run
synthesis/self-review against the real LLM (costs money); ``--token-cap`` stops
the run before overspending. Character budgets are characters, never tokens.

Usage::

    # coverage dry run for the 12-case pilot (no model calls)
    python scripts/eval_evidence_budget.py --sample-per-category 1

    # 4-run live smoke (2 cases x 2 budgets), explicit cost cap
    python scripts/eval_evidence_budget.py --live --cases F200-001,F200-173 \
        --budgets 12000,48000 --limit 4 --token-cap 400000

    # full 12-case x up to 4 budgets (max 48 case-runs)
    python scripts/eval_evidence_budget.py --live --sample-per-category 1 \
        --budgets 12000,24000,32000,48000 --token-cap 3000000
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import json
import sys
import time
from collections import defaultdict
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO))

DEFAULT_SNAPSHOT_ROOT = Path(r"D:\deepchoice-data\outputs")
DEFAULT_OUTPUT = REPO / "docs" / "increment" / "scratch" / "b2-evidence-budget-runs.json"
DEFAULT_INDEX_CACHE = REPO / "docs" / "increment" / "scratch" / "b2-snapshot-index.json"

_STATE_KEYS = (
    "task", "sub_questions", "adapted_queries", "search_results",
    "source_scores", "conflicts", "conflict_check", "empty_sources",
    "partial_failures", "evidence_chains",
)


def _compact(value) -> str:
    return " ".join(str(value or "").split())


def _load_cases(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    return data["cases"] if isinstance(data, dict) else data


def _build_snapshot_index(snapshot_root: Path, wanted_queries: set[str],
                          cache_path: Path) -> dict[str, str]:
    """Map compact task query -> latest snapshot path (cached)."""
    if cache_path.is_file():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if cached.get("snapshot_root") == str(snapshot_root):
                return {q: p for q, p in cached["index"].items()
                        if q in wanted_queries}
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
        previous = index.get(query)
        if previous is None or mtime > previous[0]:
            index[query] = (mtime, str(path))
        if count % 200 == 0:
            print(f"  indexed {count}/{len(files)} snapshots...", flush=True)
    resolved = {query: pair[1] for query, pair in index.items()}
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(
        {"snapshot_root": str(snapshot_root), "index": resolved},
        ensure_ascii=False, indent=1), encoding="utf-8")
    return resolved


def _select_cases(cases: list[dict], *, case_ids: str | None,
                  sample_per_category: int) -> list[dict]:
    if case_ids:
        wanted = [item.strip() for item in case_ids.split(",") if item.strip()]
        by_id = {case["id"]: case for case in cases}
        missing = [case_id for case_id in wanted if case_id not in by_id]
        if missing:
            raise SystemExit(f"unknown case ids: {missing}")
        return [by_id[case_id] for case_id in wanted]
    grouped: dict[str, list[dict]] = defaultdict(list)
    for case in cases:
        grouped[case.get("category", "unknown")].append(case)
    selected: list[dict] = []
    for category in sorted(grouped):
        selected.extend(sorted(grouped[category], key=lambda c: c["id"])[:sample_per_category])
    # Stable deterministic order for pairing/reporting.
    return sorted(selected, key=lambda c: c["id"])


def _base_state(snapshot: dict) -> dict:
    state = {key: copy.deepcopy(snapshot.get(key)) for key in _STATE_KEYS
             if key in snapshot}
    state["token_usage"] = []
    state["quality_signals"] = []
    return state


def _package_metrics(state: dict, budget: int) -> dict:
    from deepchoice.agents.conclusion_synthesizer import build_source_registry
    from deepchoice.utils.candidate_identity import (
        evidence_focus_terms_for_state, shared_evidence_package)

    registry = build_source_registry(state.get("evidence_chains") or [])
    package = shared_evidence_package(
        registry["entries"],
        focus_terms=evidence_focus_terms_for_state(state),
        budget_chars=budget)
    return {
        "sources": package["sources"],
        "budget_chars": package["budget_chars"],
        "stored_chars": package["total_stored_chars"],
        "visible_chars": package["visible_chars"],
        "omitted_chars": package["omitted_chars"],
        "visible_ratio": package["visible_ratio"],
        "omitted_sources": package["omitted_sources"],
        "fully_included_sources": package["fully_included_sources"],
        "decision_window_hits": package["decision_window_hits"],
        "full_included": package["full_included"],
    }


def _first_signal(result: dict, agent: str) -> dict:
    """First quality signal published by one agent in an agent result."""
    for signal in result.get("quality_signals") or []:
        if isinstance(signal, dict) and signal.get("agent") == agent:
            return signal
    return {}


async def _live_replay(state: dict, budget: int) -> dict:
    """Re-run synthesis -> report -> self-review against one fixed state."""
    from deepchoice.agents import conclusion_synthesizer as cs
    from deepchoice.agents import report_generator as rg
    from deepchoice.agents import self_reviewer as sr
    from deepchoice.utils import candidate_identity as cid

    working = copy.deepcopy(state)
    saved = cid.EVIDENCE_INPUT_BUDGET_CHARS
    cid.EVIDENCE_INPUT_BUDGET_CHARS = int(budget)
    started = time.monotonic()
    try:
        synthesis = await cs.ConclusionSynthesizerAgent().run(working)
        synth_signal = _first_signal(synthesis, "conclusion_synthesizer")
        working.update(synthesis)
        report = await rg.ReportGeneratorAgent().run(working)
        working.update(report)
        review = await sr.SelfReviewerAgent().run(working)
        review_signal = _first_signal(review, "self_reviewer")
        working.update(review)
    finally:
        cid.EVIDENCE_INPUT_BUDGET_CHARS = saved
    elapsed = round(time.monotonic() - started, 2)
    tokens = sum(int(row.get("total_tokens") or 0)
                 for row in working.get("token_usage") or []
                 if isinstance(row, dict))
    recommendation = working.get("final_recommendation") or {}
    # Read coverage from the synthesis signal captured before the self-reviewer
    # result (which carries only its own signal) replaced the signal list.
    evidence = {
        key: synth_signal.get(f"evidence_{key}")
        for key in ("visible_ratio", "omitted_sources", "fully_included_sources",
                    "decision_window_hits", "visible_chars", "stored_chars",
                    "omitted_chars", "input_budget_chars")
    }
    return {
        "tokens": tokens,
        "elapsed_s": elapsed,
        "decision_status": recommendation.get("decision_status"),
        "winner": recommendation.get("winner"),
        "confidence": working.get("confidence"),
        "report_chars": len(str(working.get("report") or "")),
        "report": str(working.get("report") or ""),
        "report_source_citations": str(working.get("report") or "").count("[Source:"),
        "evidence": evidence,
        "synth_signal": synth_signal,
        "review_signal": review_signal,
    }


async def run_replay(args) -> dict:
    cases = _load_cases(Path(args.cases_file))
    selected = _select_cases(
        cases, case_ids=args.cases, sample_per_category=args.sample_per_category)
    wanted = {_compact(case["task"]["query"]) for case in selected}
    print(f"selected {len(selected)} cases; indexing snapshots...", flush=True)
    index = _build_snapshot_index(
        Path(args.snapshot_root), wanted, Path(args.index_cache))
    missing = [case["id"] for case in selected
               if _compact(case["task"]["query"]) not in index]
    if missing:
        raise SystemExit(f"no archived snapshot for cases: {missing}")

    snapshots: dict[str, dict] = {}
    for case in selected:
        path = Path(index[_compact(case["task"]["query"])])
        snapshots[case["id"]] = json.loads(path.read_text(encoding="utf-8"))

    budgets = [int(item) for item in args.budgets.split(",") if item.strip()]
    repeats = max(1, int(args.repeats))
    plan = [(case, budget, repeat_index)
            for case in selected
            for budget in budgets
            for repeat_index in range(repeats)]
    if args.limit:
        plan = plan[:args.limit]
    print(f"planned {len(plan)} case-runs ({repeats} repeat(s)/cell); "
          f"live={bool(args.live)} concurrency={max(1, args.concurrency)}",
          flush=True)

    runs: list[dict] = []
    spent_tokens = 0
    stopped = None
    semaphore = asyncio.Semaphore(max(1, args.concurrency))

    async def run_one(position: int, case: dict, budget: int,
                      repeat_index: int) -> None:
        nonlocal spent_tokens, stopped
        async with semaphore:
            if args.live and spent_tokens >= args.token_cap:
                stopped = stopped or "token_cap_reached"
                return
            snapshot = snapshots[case["id"]]
            base = _base_state(snapshot)
            row = {
                "case_id": case["id"],
                "category": case.get("category"),
                "scene": case.get("scene"),
                "snapshot": index[_compact(case["task"]["query"])],
                "budget_chars": budget,
                "repeat_index": repeat_index,
                "dry_run": not args.live,
            }
            label = f"{case['id']} budget={budget} repeat={repeat_index}"
            if args.live:
                result = await _live_replay(base, budget)
                spent_tokens += result["tokens"]
                row.update(result)
                print(f"  [{position + 1}/{len(plan)}] {label} "
                      f"tokens={result['tokens']} "
                      f"visible_ratio={result['evidence'].get('visible_ratio')} "
                      f"status={result.get('decision_status')} "
                      f"elapsed={result['elapsed_s']}s (spent={spent_tokens})",
                      flush=True)
            else:
                row["evidence"] = _package_metrics(base, budget)
                print(f"  [{position + 1}/{len(plan)}] {label} "
                      f"visible_ratio={row['evidence']['visible_ratio']} "
                      f"omitted_sources={row['evidence']['omitted_sources']} "
                      f"decision_hits={row['evidence']['decision_window_hits']}",
                      flush=True)
            row["cumulative_tokens"] = spent_tokens
            runs.append(row)

    await asyncio.gather(*[
        run_one(position, case, budget, repeat_index)
        for position, (case, budget, repeat_index) in enumerate(plan)
    ])
    # Completion order varies under concurrency; keep the planned order stable.
    order = {(case["id"], budget, repeat_index): position
             for position, (case, budget, repeat_index) in enumerate(plan)}
    runs.sort(key=lambda row: order.get(
        (row["case_id"], row["budget_chars"], row.get("repeat_index", 0)),
        len(plan)))

    return {
        "meta": {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "live": bool(args.live),
            "concurrency": max(1, args.concurrency),
            "snapshot_root": str(args.snapshot_root),
            "budgets": budgets,
            "cases": [case["id"] for case in selected],
            "token_cap": args.token_cap,
            "spent_tokens": spent_tokens,
            "stopped": stopped,
            "case_runs": len(runs),
            "label": ("offline evidence-budget replay: archived evidence, "
                      "synthesis+self-review only, no retrieval"),
        },
        "runs": runs,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="B2 offline evidence-budget replay")
    parser.add_argument("--cases-file", default=str(REPO / "benchmarks" / "cases_formal_200.json"))
    parser.add_argument("--cases", default=None,
                        help="comma-separated case ids (default: deterministic sample)")
    parser.add_argument("--sample-per-category", type=int, default=1)
    parser.add_argument("--budgets", default="12000,24000,32000,48000")
    parser.add_argument("--limit", type=int, default=0,
                        help="max case-runs (0 = all)")
    parser.add_argument("--snapshot-root", default=str(DEFAULT_SNAPSHOT_ROOT))
    parser.add_argument("--index-cache", default=str(DEFAULT_INDEX_CACHE))
    parser.add_argument("--output", default=str(DEFAULT_OUTPUT))
    parser.add_argument("--live", action="store_true",
                        help="call the real LLM (costs money); default is coverage-only")
    parser.add_argument("--concurrency", type=int, default=1,
                        help="parallel case-runs (default 1; each is an independent replay)")
    parser.add_argument("--repeats", type=int, default=1,
                        help="repeat each (case, budget) cell N times (same code/data)")
    parser.add_argument("--token-cap", type=int, default=400_000)
    args = parser.parse_args()

    if args.live:
        from deepchoice.server.env_config import load_environment
        if not load_environment():
            print("warning: no shared dotenv file loaded; relying on the process "
                  "environment for credentials", flush=True)

    report = asyncio.run(run_replay(args))
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=1),
                      encoding="utf-8")
    meta = report["meta"]
    print("\n" + "=" * 70)
    print(f"B2 offline evidence-budget replay ({'LIVE' if meta['live'] else 'DRY'})")
    print(f"  case-runs: {meta['case_runs']}  spent_tokens: {meta['spent_tokens']}")
    print(f"  stopped: {meta['stopped'] or 'completed'}")
    print(f"  output: {output}")
    print("  label:", meta["label"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
