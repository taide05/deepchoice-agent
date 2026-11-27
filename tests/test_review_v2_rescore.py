"""B3 rescore tool tests: scoring definitions, aggregates, summary, audit.

The tool must reproduce the five keyword definitions from saved findings only —
these tests pin them with synthetic eval/result documents (no model call, no
network).
"""
from __future__ import annotations

import json

import pytest

from deepchoice.agents import review_v2 as rv
from scripts import rescore_review_v2_eval as rescore

# A primary keyword that carries a double quote: serializing the finding with
# json.dumps would escape it, so this also pins the "anywhere" implementation.
PRIMARY = 'PRIMARY "TOKEN"'
SECONDARY = "secondary-token"


def _record(record_id: str, error_class: str | None, *, split: str = "dev",
            role: str = "seeded", keywords: list[str] | None = None,
            original_report: str = "", injected_text: str = "",
            report: str = "") -> dict:
    return {
        "record_id": record_id,
        "case_id": record_id.replace("dev-", "F200-"),
        "split": split,
        "role": role,
        "class": error_class,
        "original_report": original_report,
        "report": report,
        "injection": {
            "detect_keywords": keywords if keywords is not None else [],
            "injected_text": injected_text,
        },
    }


def _eval_data() -> dict:
    return {"meta": {}, "records": [
        _record("dev-claim", "unsupported_claim",
                keywords=[PRIMARY, SECONDARY],
                injected_text=f"the report now says {PRIMARY}",
                original_report="clean archived report",
                report=f"the report now says {PRIMARY}"),
        _record("dev-why", "citation_mismatch",
                keywords=[PRIMARY, SECONDARY],
                injected_text=f"injected {PRIMARY}",
                original_report=f"the archived report already said {PRIMARY}",
                report=f"injected {PRIMARY}"),
        _record("dev-any", "reversed_comparison",
                keywords=[PRIMARY, SECONDARY],
                injected_text="injected without the primary",
                original_report="clean archived report",
                report="injected without the primary"),
        _record("dev-clean", None, role="clean"),
    ]}


def _result_data() -> dict:
    return {
        "meta": {"split": "dev", "aggressive": "kept"},
        "comparison": {"s2_overall": {"seeded_detection_rate": 0.611}},
        "rows": [
            # primary in the claim -> claim match
            {"case_id": "F200-claim", "record_id": "dev-claim", "split": "dev",
             "role": "seeded", "class": "unsupported_claim",
             "tokens": 100, "model_calls": 2, "elapsed_s": 1.5,
             "findings_a": [{"kind": "unsupported_claim",
                             "claim": f"claim text with {PRIMARY} inside",
                             "why": "x", "confidence": "high"}],
             "findings_b": []},
            # primary only in why -> NOT a claim match, is an anywhere match
            {"case_id": "F200-why", "record_id": "dev-why", "split": "dev",
             "role": "seeded", "class": "citation_mismatch",
             "tokens": 200, "model_calls": 2, "elapsed_s": 2.5,
             "findings_a": [{"kind": "citation_mismatch",
                             "claim": "wrongly cited claim",
                             "why": f"the referenced source never says {PRIMARY}",
                             "confidence": "medium"}],
             "findings_b": []},
            # only a secondary keyword anywhere -> any-keyword match only
            {"case_id": "F200-any", "record_id": "dev-any", "split": "dev",
             "role": "seeded", "class": "reversed_comparison",
             "tokens": 300, "model_calls": 2, "elapsed_s": 3.5,
             "findings_a": [{"kind": "reversed_comparison",
                             "claim": f"uses only the {SECONDARY}",
                             "why": "secondary", "confidence": "low"}],
             "findings_b": []},
            {"case_id": "F200-clean", "record_id": "dev-clean", "split": "dev",
             "role": "clean", "class": None,
             "tokens": 50, "model_calls": 2, "elapsed_s": 0.5,
             "findings_a": [{"kind": "citation_mismatch", "claim": "noise",
                             "why": "noise"}],
             "findings_b": []},
        ],
    }


def _by_case(rows: list[dict]) -> dict[str, dict]:
    return {row["case_id"]: row for row in rows}


def test_expected_agent_mapping_matches_the_real_agent_kind_sets():
    for kind in rv.EVIDENCE_KINDS:
        assert rescore.EXPECTED_AGENT_BY_KIND[kind] == rv.EvidenceGapReviewerAgent.tag
    for kind in rv.DECISION_KINDS:
        assert rescore.EXPECTED_AGENT_BY_KIND[kind] == \
            rv.DecisionConsistencyReviewerAgent.tag


def test_primary_only_in_why_is_not_a_claim_match_but_is_an_anywhere_match():
    eval_data = _eval_data()
    result = _result_data()
    result_doc, _, _ = rescore.rescore(eval_data, result)
    row = _by_case(result_doc["rows"])["F200-why"]
    assert row["matched_finding"] is False
    assert row["matched_finding_primary_anywhere"] is True
    assert row["matched_any_keyword"] is True
    assert row["detected"] is True
    assert row["primary_keyword"] == PRIMARY


def test_claim_match_requires_correct_kind_and_claim_field():
    eval_data = _eval_data()
    result = _result_data()
    result_doc, _, _ = rescore.rescore(eval_data, result)
    rows = _by_case(result_doc["rows"])
    claim_row = rows["F200-claim"]
    assert claim_row["matched_finding"] is True
    assert claim_row["matched_finding_primary_anywhere"] is True
    # Any-keyword match is looser than a primary-keyword match.
    any_row = rows["F200-any"]
    assert any_row["matched_finding"] is False
    assert any_row["matched_finding_primary_anywhere"] is False
    assert any_row["matched_any_keyword"] is True


def test_detected_is_loose_and_expected_agent_is_restricted():
    eval_data = _eval_data()
    result = _result_data()
    result_doc, _, _ = rescore.rescore(eval_data, result)
    rows = _by_case(result_doc["rows"])
    # reversed_comparison belongs to the decision agent, but the only mention is
    # in the evidence-agent findings: loose detection is true, the expected-agent
    # definition is not.
    any_row = rows["F200-any"]
    assert any_row["expected_agent"] == "review_v2_decision"
    assert any_row["detected"] is True
    assert any_row["detected_by_expected_agent"] is False
    claim_row = rows["F200-claim"]
    assert claim_row["expected_agent"] == "review_v2_evidence"
    assert claim_row["detected_by_expected_agent"] is True


def test_aggregate_and_per_class_are_recomputed_consistently():
    eval_data = _eval_data()
    result = _result_data()
    result_doc, summary, _ = rescore.rescore(eval_data, result)
    aggregate = summary["aggregate"]
    assert aggregate["records"] == 4
    assert aggregate["seeded"] == 3
    assert aggregate["clean"] == 1
    assert aggregate["seeded_detection_rate"] == 1.0
    assert aggregate["seeded_matched_finding_count"] == 1
    assert aggregate["seeded_matched_finding_rate"] == 0.333
    assert aggregate["seeded_matched_finding_primary_anywhere_count"] == 2
    assert aggregate["seeded_matched_finding_primary_anywhere_rate"] == 0.667
    assert aggregate["seeded_matched_any_keyword_count"] == 3
    assert aggregate["seeded_matched_any_keyword_rate"] == 1.0
    assert aggregate["findings_total"] == 4
    assert aggregate["tokens_total"] == 650
    assert aggregate["model_calls_total"] == 8
    assert aggregate["clean_findings_total"] == 1
    per_class = aggregate["per_class"]
    assert per_class["unsupported_claim"]["matched_finding"] == 1
    assert per_class["citation_mismatch"]["matched_finding"] == 0
    assert per_class["citation_mismatch"]["matched_finding_primary_anywhere"] == 1
    assert per_class["reversed_comparison"]["matched_any_keyword"] == 1
    # Sum of per-class counts must equal the seeded total (report consistency).
    assert sum(stats["matched_finding"] for stats in per_class.values()) == \
        aggregate["seeded_matched_finding_count"]
    assert sum(stats["matched_finding_primary_anywhere"]
               for stats in per_class.values()) == \
        aggregate["seeded_matched_finding_primary_anywhere_count"]


def test_summary_rows_omit_finding_bodies_and_keep_evidence_fields():
    eval_data = _eval_data()
    summary = rescore.rescore(eval_data, _result_data())[1]
    for row in summary["rows"]:
        assert "findings_a" not in row and "findings_b" not in row
    claim_row = _by_case(summary["rows"])["F200-claim"]
    assert claim_row["tokens"] == 100
    assert claim_row["model_calls"] == 2
    assert claim_row["elapsed_s"] == 1.5
    assert claim_row["findings_total"] == 1
    assert claim_row["matched_finding"] is True
    assert "matched_finding_primary_anywhere" in claim_row
    assert summary["comparison"]["s2_overall"]["seeded_detection_rate"] == 0.611


def test_primary_keyword_audit_counts_original_and_injected_occurrences():
    audit = rescore.build_primary_keyword_audit(_eval_data())
    totals = audit["totals"]
    assert totals["n"] == 3
    # dev-why's primary already exists in the archived report; the other two do not.
    assert totals["primary_in_original_report"] == 1
    assert totals["primary_in_injected_text"] == 2
    assert totals["primary_in_modified_report"] == 2
    assert audit["per_class"]["citation_mismatch"]["primary_in_original_report"] == 1
    assert audit["per_class"]["unsupported_claim"]["primary_in_original_report"] == 0
    assert audit["per_split"]["dev"]["n"] == 3
    assert "recall" in audit["meta"]["definitions"]["interpretation"]


def test_finding_text_sees_escaped_characters_in_any_field():
    finding = {"claim": "nothing", "why": f"earlier > {PRIMARY} < here",
               "evidence_ref": {"nested": [PRIMARY]}}
    text = rescore._finding_text(finding)
    assert PRIMARY.lower() in text
    # json.dumps would render the quote as \" and hide the literal keyword.
    assert PRIMARY.lower() not in json.dumps(finding, ensure_ascii=False).lower()


def test_main_writes_result_summary_and_audit_and_dry_run_writes_nothing(tmp_path):
    eval_path = tmp_path / "b3-review-eval-full.json"
    result_path = tmp_path / "b3-v2-dev-eval.json"
    summary_path = tmp_path / "b3-v2-dev-eval-summary.json"
    audit_path = tmp_path / "b3-primary-keyword-audit.json"
    eval_path.write_text(json.dumps(_eval_data(), ensure_ascii=False),
                         encoding="utf-8")
    result_path.write_text(json.dumps(_result_data(), ensure_ascii=False),
                           encoding="utf-8")
    argv = ["--eval", str(eval_path), "--result", str(result_path),
            "--summary-out", str(summary_path), "--audit-out", str(audit_path)]
    assert rescore.main(argv) == 0
    for path in (result_path, summary_path, audit_path):
        assert path.is_file(), path

    result_doc = json.loads(result_path.read_text(encoding="utf-8"))
    summary_doc = json.loads(summary_path.read_text(encoding="utf-8"))
    assert result_doc["rows"][0]["findings_a"], "findings must be preserved"
    assert "rescored_at" in result_doc["meta"]
    # The original meta (split, token cap, ...) is preserved and the rescore
    # provenance fields are added; downstream tools read meta["split"].
    assert result_doc["meta"]["aggressive"] == "kept"
    assert result_doc["meta"]["rescored_by"] == "scripts/rescore_review_v2_eval.py"
    assert summary_doc["meta"] == result_doc["meta"]
    assert summary_doc["rows"][0]["matched_finding"] is True
    assert json.loads(audit_path.read_text(encoding="utf-8"))["totals"]["n"] == 3

    # --dry-run must not touch any file.
    mirrors = {path: path.read_bytes()
               for path in (result_path, summary_path, audit_path)}
    assert rescore.main(argv + ["--dry-run"]) == 0
    for path, payload in mirrors.items():
        assert path.read_bytes() == payload


def test_result_row_without_findings_is_rejected():
    eval_data = _eval_data()
    result = _result_data()
    result["rows"] = [{"case_id": "F200-claim", "record_id": "dev-claim",
                       "role": "seeded", "class": "unsupported_claim"}]
    with pytest.raises(ValueError, match="no saved findings"):
        rescore.rescore(eval_data, result)
