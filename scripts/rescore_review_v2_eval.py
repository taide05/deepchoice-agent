"""B3 v2 eval rescore: rebuild the keyword-match metrics from the saved findings.

The v2 evaluation run saved every record's raw Agent findings in its result JSON
(``findings_a`` / ``findings_b``). This tool re-derives the scoring metrics from
that already-saved material without calling any model, so the result JSON, the
committable summary and the report can be made consistent after the scoring
definitions were tightened.

Definitions (per seeded record; ``findings`` = findings_a + findings_b):

* ``primary_keyword`` = ``record.injection.detect_keywords[0]`` (the distinctive
  token of the injected error: fabricated number, wrong citation title, gap
  source, reversed winner, ...).
* ``matched_finding`` = a finding whose ``kind`` equals the gold class **and**
  whose ``claim`` contains the primary keyword.
* ``matched_finding_primary_anywhere`` = a correct-kind finding whose whole
  finding text (any field) contains the primary keyword.
* ``matched_any_keyword`` = a correct-kind finding whose whole finding text
  contains at least one gold keyword.
* ``detected`` = at least one gold keyword appears in any Agent finding (the
  loose recall definition kept from the original run).
* ``detected_by_expected_agent`` = at least one gold keyword appears in the
  findings of the Agent whose kind set covers the gold class.

Usage::

    python scripts/rescore_review_v2_eval.py \
      --eval docs/increment/scratch/b3-review-eval-full.json \
      --result docs/increment/scratch/b3-v2-dev-eval.json \
      --summary-out docs/increment/scratch/b3-v2-dev-eval-summary.json

The ``--result`` file is rewritten in place with the recomputed metrics (the
saved findings are preserved). The summary JSON is the committable aggregate plus
per-row metrics without finding bodies. The primary-keyword audit covers every
seeded record of the eval set (both splits) and is written once per invocation to
the same deterministic content.

No live/model call is made anywhere in this module.
"""
from __future__ import annotations

import argparse
import json
import statistics
import time
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DEFAULT_EVAL = REPO / "docs" / "increment" / "scratch" / "b3-review-eval-full.json"
DEFAULT_AUDIT = (REPO / "docs" / "increment" / "scratch"
                 / "b3-primary-keyword-audit.json")

# Mirrors ``review_v2.EVIDENCE_KINDS`` / ``DECISION_KINDS`` without importing the
# agent module (the scoring tool must stay import-light and model-free). The
# tests cross-check this mapping against the real agent constants.
EVIDENCE_AGENT = "review_v2_evidence"
DECISION_AGENT = "review_v2_decision"
EXPECTED_AGENT_BY_KIND = {
    "unsupported_claim": EVIDENCE_AGENT,
    "citation_mismatch": EVIDENCE_AGENT,
    "retrieval_gap_as_fact": EVIDENCE_AGENT,
    "conflict_contradiction": DECISION_AGENT,
    "reversed_comparison": DECISION_AGENT,
    "constraint_violation": DECISION_AGENT,
}

SCORING_DEFINITIONS = {
    "primary_keyword": "record.injection.detect_keywords[0]",
    "matched_finding": "correct kind and primary keyword in finding.claim",
    "matched_finding_primary_anywhere":
        "correct kind and primary keyword anywhere in the finding JSON",
    "matched_any_keyword":
        "correct kind and any gold keyword anywhere in the finding JSON",
    "detected": "any gold keyword in any Agent finding (loose recall)",
    "detected_by_expected_agent":
        "any gold keyword in the expected Agent's findings",
}


def _load_json(path: Path | str) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _write_json(path: Path | str, payload: dict) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                      encoding="utf-8")


def _finding_text(finding: dict) -> str:
    """All string content of a finding, lowercased.

    Serializing the finding with ``json.dumps`` would hide a keyword that carries
    JSON-escaped characters (for example a double quote from a frontmatter
    fragment in a conflict claim). Walking the values matches the user-visible
    "keyword appears anywhere in the finding" definition without that artifact.
    """
    parts: list[str] = []

    def walk(value) -> None:
        if isinstance(value, str):
            parts.append(value)
        elif isinstance(value, dict):
            for item in value.values():
                walk(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                walk(item)
        elif value is not None:
            parts.append(json.dumps(value, ensure_ascii=False))

    walk(finding)
    return "\n".join(parts).lower()


def _findings_text(findings: list[dict]) -> str:
    return "\n".join(_finding_text(finding) for finding in findings)


def _rate(count: int, total: int) -> float | None:
    return round(count / total, 3) if total else None


def _int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def score_record(record: dict, row: dict) -> dict:
    """Recompute one result row from its saved findings (no model call)."""
    gold = record.get("injection") or {}
    keywords = [str(item) for item in gold.get("detect_keywords") or [] if item]
    primary = keywords[0] if keywords else ""
    findings_a = [item for item in (row.get("findings_a") or [])
                  if isinstance(item, dict)]
    findings_b = [item for item in (row.get("findings_b") or [])
                  if isinstance(item, dict)]
    findings = findings_a + findings_b
    expected_tag = EXPECTED_AGENT_BY_KIND.get(str(record.get("class") or ""))
    if expected_tag == EVIDENCE_AGENT:
        expected_findings = findings_a
    elif expected_tag == DECISION_AGENT:
        expected_findings = findings_b
    else:
        expected_findings = []
    gold_class = record.get("class")
    primary_lower = primary.lower()
    keyword_lowers = [keyword.lower() for keyword in keywords]
    texts = [(item, _finding_text(item)) for item in findings]
    expected_text = _findings_text(expected_findings)
    all_text = "\n".join(text for _, text in texts)

    hits_any = [keyword for keyword, lower in zip(keywords, keyword_lowers)
                if lower in all_text]
    hits_expected = [keyword for keyword, lower in zip(keywords, keyword_lowers)
                     if lower in expected_text]

    def correct_kind(item: dict) -> bool:
        return item.get("kind") == gold_class

    matched_claim: list[dict] = []
    matched_anywhere: list[dict] = []
    matched_any: list[dict] = []
    for item, text in texts:
        if not correct_kind(item):
            continue
        claim = str(item.get("claim") or "").lower()
        if primary_lower and primary_lower in claim:
            matched_claim.append(item)
        if primary_lower and primary_lower in text:
            matched_anywhere.append(item)
        if any(lower in text for lower in keyword_lowers):
            matched_any.append(item)

    return {
        "case_id": record.get("case_id"),
        "record_id": record.get("record_id"),
        "split": record.get("split"),
        "role": record.get("role"),
        "class": gold_class,
        "expected_agent": expected_tag,
        "primary_keyword": primary or None,
        "tokens": _int(row.get("tokens")),
        "model_calls": _int(row.get("model_calls")),
        "elapsed_s": row.get("elapsed_s"),
        "findings_a": findings_a,
        "findings_b": findings_b,
        "findings_total": len(findings),
        "findings_by_kind": dict(Counter(item.get("kind") for item in findings)),
        "detected": bool(hits_any),
        "detection_hits": hits_any,
        "detected_by_expected_agent": bool(hits_expected),
        "expected_agent_hits": hits_expected,
        "matched_finding": bool(matched_claim),
        "matched_finding_count": len(matched_claim),
        "matched_finding_primary_anywhere": bool(matched_anywhere),
        "matched_finding_primary_anywhere_count": len(matched_anywhere),
        "matched_any_keyword": bool(matched_any),
        "matched_any_keyword_count": len(matched_any),
        "clean_emitted_findings": len(findings) if record.get("role") == "clean"
                                  else None,
    }


def _per_class(seeded: list[dict]) -> dict:
    classes: dict[str, dict] = {}
    for error_class in sorted({str(row.get("class")) for row in seeded}):
        subset = [row for row in seeded if row.get("class") == error_class]
        count = len(subset)
        classes[error_class] = {
            "n": count,
            "detected": sum(1 for row in subset if row["detected"]),
            "detected_by_expected_agent": sum(
                1 for row in subset if row["detected_by_expected_agent"]),
            "matched_finding": sum(1 for row in subset if row["matched_finding"]),
            "matched_finding_primary_anywhere": sum(
                1 for row in subset if row["matched_finding_primary_anywhere"]),
            "matched_any_keyword": sum(
                1 for row in subset if row["matched_any_keyword"]),
            "detection_rate": _rate(
                sum(1 for row in subset if row["detected"]), count),
            "expected_agent_rate": _rate(
                sum(1 for row in subset if row["detected_by_expected_agent"]),
                count),
            "matched_finding_rate": _rate(
                sum(1 for row in subset if row["matched_finding"]), count),
            "matched_finding_primary_anywhere_rate": _rate(
                sum(1 for row in subset
                    if row["matched_finding_primary_anywhere"]), count),
            "matched_any_keyword_rate": _rate(
                sum(1 for row in subset if row["matched_any_keyword"]), count),
            "tokens_mean": round(statistics.mean(
                row.get("tokens") or 0 for row in subset), 1),
        }
    return classes


def build_summary(result: dict, rescored_rows: list[dict],
                  meta_extra: dict | None = None) -> dict:
    """Aggregate the rescored rows into the committable summary document."""
    seeded = [row for row in rescored_rows if row.get("role") == "seeded"]
    clean = [row for row in rescored_rows if row.get("role") == "clean"]
    tokens = [row.get("tokens") or 0 for row in rescored_rows]
    clean_with_findings = [row for row in clean
                           if (row.get("findings_total") or 0) > 0]
    aggregate = {
        "records": len(rescored_rows),
        "seeded": len(seeded),
        "clean": len(clean),
        "seeded_detection_rate": _rate(
            sum(1 for row in seeded if row["detected"]), len(seeded)),
        "seeded_expected_agent_rate": _rate(
            sum(1 for row in seeded if row["detected_by_expected_agent"]),
            len(seeded)),
        "seeded_matched_finding_rate": _rate(
            sum(1 for row in seeded if row["matched_finding"]), len(seeded)),
        "seeded_matched_finding_primary_anywhere_rate": _rate(
            sum(1 for row in seeded if row["matched_finding_primary_anywhere"]),
            len(seeded)),
        "seeded_matched_any_keyword_rate": _rate(
            sum(1 for row in seeded if row["matched_any_keyword"]), len(seeded)),
        "seeded_matched_finding_count": sum(
            1 for row in seeded if row["matched_finding"]),
        "seeded_matched_finding_primary_anywhere_count": sum(
            1 for row in seeded if row["matched_finding_primary_anywhere"]),
        "seeded_matched_any_keyword_count": sum(
            1 for row in seeded if row["matched_any_keyword"]),
        "clean_with_findings": len(clean_with_findings),
        "clean_with_findings_rate": _rate(len(clean_with_findings), len(clean)),
        "clean_findings_total": sum(int(row.get("findings_total") or 0)
                                    for row in clean),
        "findings_total": sum(int(row.get("findings_total") or 0)
                              for row in rescored_rows),
        "tokens_total": sum(tokens),
        "tokens_mean": round(statistics.mean(tokens), 1) if tokens else None,
        "model_calls_total": sum(int(row.get("model_calls") or 0)
                                 for row in rescored_rows),
        "by_kind": dict(Counter(item.get("kind") for row in rescored_rows
                                for item in (row.get("findings_a") or [])
                                + (row.get("findings_b") or []))),
        "per_class": _per_class(seeded),
        "scoring": dict(SCORING_DEFINITIONS),
    }
    meta = dict(result.get("meta") or {})
    meta.update(meta_extra or {})
    summary_rows = []
    for row in rescored_rows:
        summary_rows.append({key: value for key, value in row.items()
                             if key not in ("findings_a", "findings_b")})
    return {
        "meta": meta,
        "aggregate": aggregate,
        "comparison": result.get("comparison") or {},
        "rows": summary_rows,
    }


def _audit_bucket(records: list[dict]) -> dict:
    bucket = {
        "n": 0,
        "primary_in_original_report": 0,
        "primary_in_injected_text": 0,
        "primary_in_modified_report": 0,
        "primary_in_original_but_not_injected": 0,
        "primary_not_found": 0,
    }
    for record in records:
        injection = record.get("injection") or {}
        keywords = [str(item) for item in injection.get("detect_keywords") or []
                    if item]
        if not keywords:
            continue
        primary = keywords[0].lower()
        original = str(record.get("original_report") or "").lower()
        injected = str(injection.get("injected_text") or "").lower()
        modified = str(record.get("report") or "").lower()
        in_original = primary in original
        in_injected = primary in injected
        bucket["n"] += 1
        bucket["primary_in_original_report"] += int(in_original)
        bucket["primary_in_injected_text"] += int(in_injected)
        bucket["primary_in_modified_report"] += int(primary in modified)
        bucket["primary_in_original_but_not_injected"] += int(
            in_original and not in_injected)
        bucket["primary_not_found"] += int(
            not in_original and not in_injected and primary not in modified)
    return bucket


def build_primary_keyword_audit(eval_data: dict) -> dict:
    """Per-class audit: is the primary keyword actually a distinctive token?

    A primary keyword that already occurs in the archived original report cannot
    be used to prove the reviewer *located* the injected error; it can only support
    a recall upper bound. The audit quantifies that per class and split.
    """
    records = [record for record in eval_data.get("records") or []
               if record.get("role") == "seeded"]
    per_class: dict[str, dict] = {}
    for error_class in sorted({str(record.get("class")) for record in records}):
        subset = [record for record in records
                  if record.get("class") == error_class]
        per_class[error_class] = _audit_bucket(subset)
    per_split: dict[str, dict] = {}
    for split in sorted({str(record.get("split")) for record in records}):
        per_split[split] = _audit_bucket(
            [record for record in records if record.get("split") == split])
    return {
        "meta": {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "eval": None,
            "label": ("B3 primary-keyword audit: where the first gold keyword "
                      "also appears, by seeded class (offline, no model call)"),
            "definitions": {
                "primary_keyword": "record.injection.detect_keywords[0]",
                "checks": [
                    "primary_in_original_report: primary occurs in the archived "
                    "report before injection",
                    "primary_in_injected_text: primary occurs in the injected text",
                    "primary_in_modified_report: primary occurs in the evaluated "
                    "(injected) report",
                ],
                "interpretation": (
                    "a primary keyword present in the original report is not "
                    "distinctive, so the matched-finding recall is an upper bound, "
                    "not a strict localisation hit rate"),
            },
        },
        "totals": _audit_bucket(records),
        "per_class": per_class,
        "per_split": per_split,
    }


def rescore(eval_data: dict, result: dict, *, eval_path: str = "",
            result_path: str = "") -> tuple[dict, dict, dict]:
    """Return (rewritten result document, summary document, audit document)."""
    index: dict[str, dict] = {}
    for record in eval_data.get("records") or []:
        for key in (record.get("record_id"), record.get("case_id")):
            if key:
                index[str(key)] = record
    rescored_rows: list[dict] = []
    for row in result.get("rows") or []:
        if not isinstance(row, dict):
            continue
        if "skipped" in row:
            rescored_rows.append(dict(row))
            continue
        record = index.get(str(row.get("record_id"))) or \
            index.get(str(row.get("case_id")))
        if record is None:
            raise ValueError(
                f"record {row.get('record_id') or row.get('case_id')!r} not found "
                f"in the eval set")
        if "findings_a" not in row and "findings_b" not in row:
            raise ValueError(
                f"result row {row.get('case_id')!r} has no saved findings; pass "
                f"the full result JSON (not the summary) as --result")
        rescored_rows.append(score_record(record, row))
    meta_extra = {
        "rescored_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "rescored_by": "scripts/rescore_review_v2_eval.py",
        "rescored_source_result": result_path,
        "rescored_eval": eval_path,
        "label": ("B3 v2 focused review agents on seeded archived reports; "
                  "findings-form, not report rewriting; keyword metrics rescored "
                  "offline from the saved findings"),
    }
    summary = build_summary(result, rescored_rows, meta_extra)
    result_doc = {
        "meta": summary["meta"],
        "aggregate": summary["aggregate"],
        "comparison": result.get("comparison") or {},
        "rows": rescored_rows,
    }
    audit = build_primary_keyword_audit(eval_data)
    audit["meta"]["eval"] = eval_path
    return result_doc, summary, audit


def _print_table(name: str, aggregate: dict) -> None:
    print(f"\n[{name}] records={aggregate['records']} "
          f"seeded={aggregate['seeded']} clean={aggregate['clean']}")
    print(f"  detected (any keyword)         : "
          f"{aggregate['seeded_detection_rate']} "
          f"({aggregate['seeded_matched_any_keyword_rate']} matched any keyword)")
    print(f"  matched_finding (in claim)     : "
          f"{aggregate['seeded_matched_finding_rate']} "
          f"({aggregate['seeded_matched_finding_count']}/{aggregate['seeded']})")
    print(f"  matched primary anywhere       : "
          f"{aggregate['seeded_matched_finding_primary_anywhere_rate']} "
          f"({aggregate['seeded_matched_finding_primary_anywhere_count']}"
          f"/{aggregate['seeded']})")
    for error_class, stats in aggregate["per_class"].items():
        print(f"  - {error_class:22s} n={stats['n']} "
              f"claim={stats['matched_finding']}/{stats['n']} "
              f"anywhere={stats['matched_finding_primary_anywhere']}/{stats['n']} "
              f"any_kw={stats['matched_any_keyword']}/{stats['n']} "
              f"detected={stats['detected']}/{stats['n']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Offline B3 v2 eval rescore (no model calls)")
    parser.add_argument("--eval", default=str(DEFAULT_EVAL))
    parser.add_argument("--result", required=True,
                        help="existing full v2 eval result JSON (with findings)")
    parser.add_argument("--summary-out", default=None,
                        help="committable summary JSON (default: <result>-summary.json)")
    parser.add_argument("--audit-out", default=str(DEFAULT_AUDIT),
                        help="primary-keyword audit JSON")
    parser.add_argument("--dry-run", action="store_true",
                        help="recompute and print without writing any file")
    args = parser.parse_args(argv)

    eval_path = Path(args.eval)
    result_path = Path(args.result)
    summary_path = Path(args.summary_out) if args.summary_out else \
        result_path.with_name(result_path.stem + "-summary.json")
    eval_data = _load_json(eval_path)
    result = _load_json(result_path)
    result_doc, summary, audit = rescore(
        eval_data, result, eval_path=str(eval_path), result_path=str(result_path))
    _print_table(result_path.stem, summary["aggregate"])
    print(f"\nprimary-keyword audit totals: "
          f"{json.dumps(audit['totals'], ensure_ascii=False)}")
    if args.dry_run:
        print("\ndry run: no files written")
        return 0
    _write_json(result_path, result_doc)
    _write_json(summary_path, summary)
    _write_json(Path(args.audit_out), audit)
    print(f"\nresult rewritten: {result_path}")
    print(f"summary written:  {summary_path}")
    print(f"audit written:    {args.audit_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
