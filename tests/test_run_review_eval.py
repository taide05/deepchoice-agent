"""B3 S2 scoring unit tests: detection/correction/false-positive contract."""
from scripts.run_review_eval import _score_record


def _record(role: str = "seeded", error_class: str = "unsupported_claim") -> dict:
    return {
        "case_id": "F200-001",
        "split": "dev",
        "role": role,
        "class": error_class,
        "injection": {
            "detect_keywords": ["FAB-1234", "Widget"],
            "expected_fix": "remove the fabricated claim",
        },
    }


def _result(applied: int = 1, rejected: int = 0) -> dict:
    return {"quality_signals": [{
        "review_status": "completed",
        "corrections_applied": applied,
        "corrections_rejected": rejected,
        "passed_count": 4,
    }]}


def _entries(checks=None, corrections=None, gaps=None) -> list[dict]:
    payload = {
        "checks": checks if checks is not None else [
            {"item": 1, "passed": True, "note": "ok"}],
        "corrections": corrections if corrections is not None else [],
        "knowledge_gaps": gaps if gaps is not None else [],
    }
    return [{"tag": "self_reviewer", "parsed": payload,
             "usage": {"total_tokens": 1000}}]


def test_detection_matches_gold_keyword_in_check_notes():
    entries = _entries(checks=[
        {"item": 1, "passed": False, "note": "FAB-1234 没有来源支持"}])
    row = _score_record(_record(), _result(applied=0), entries,
                        [entry["usage"] for entry in entries])
    assert row["detected"] is True
    assert row["detection_hits"] == ["FAB-1234"]
    assert row["corrected"] is False


def test_correction_requires_gold_keyword_and_an_applied_correction():
    entries = _entries(corrections=[{
        "option": "", "field": "evidence_summary", "action": "revise",
        "corrected": "删除 FAB-1234", "reason": "该数字没有来源",
    }])
    applied = _score_record(_record(), _result(applied=1), entries,
                            [entry["usage"] for entry in entries])
    rejected = _score_record(_record(), _result(applied=0, rejected=1), entries,
                             [entry["usage"] for entry in entries])
    assert applied["detected"] is True
    assert applied["corrected"] is True
    assert rejected["corrected"] is False


def test_missed_error_is_not_detected():
    entries = _entries(checks=[
        {"item": 1, "passed": False, "note": "unrelated gap"}])
    row = _score_record(_record(), _result(applied=0), entries,
                        [entry["usage"] for entry in entries])
    assert row["detected"] is False
    assert row["detection_hits"] == []


def test_clean_record_false_positive_counts_any_emitted_correction():
    entries = _entries(corrections=[{
        "option": "Alpha", "field": "key_strength", "action": "revise",
        "corrected": "更谨慎的表述", "reason": "措辞过强",
    }])
    row = _score_record(_record(role="clean", error_class=None),
                        _result(applied=1), entries,
                        [entry["usage"] for entry in entries])
    assert row["false_positive"] is True
    clean_without = _score_record(_record(role="clean", error_class=None),
                                  _result(applied=0), _entries(),
                                  [{"total_tokens": 10}])
    assert clean_without["false_positive"] is False


def test_tokens_and_call_counts_come_from_usage_entries():
    entries = [
        {"tag": "self_reviewer", "parsed": None,
         "usage": {"total_tokens": 1200}},
        {"tag": "self_reviewer", "parsed": None,
         "usage": {"total_tokens": 800}},
    ]
    row = _score_record(_record(), _result(applied=0), entries,
                        [entry["usage"] for entry in entries])
    assert row["tokens"] == 2000
    assert row["model_calls"] == 2
    assert row["call_tags"] == {"self_reviewer": 2}
