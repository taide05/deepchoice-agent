"""B3 S4b tests: finding grouping, stratified sampling and aggregation helpers."""
import json

from scripts.review_finding_precision import (
    _finding_matches_gold,
    build_pool,
    sample_pool,
)


def _record(record_id, role, error_class=None, keywords=None):
    return {
        "record_id": record_id,
        "case_id": record_id,
        "role": role,
        "class": error_class,
        "snapshot": "/dev/null",
        "report": "report text",
        "injection": ({"injected_class": error_class,
                       "detect_keywords": keywords or []}
                      if error_class else {"injected_class": None}),
    }


def _finding(kind, claim):
    return {"kind": kind, "claim": claim, "evidence_ref": "ref", "why": "why"}


def test_finding_matches_gold_uses_the_primary_keyword():
    record = _record("r1", "seeded", "unsupported_claim", ["FAB-1234", "Widget"])
    assert _finding_matches_gold(record, _finding("unsupported_claim",
                                                  "FAB-1234 appears here")) is True
    # Secondary keyword alone is not a gold match anymore.
    assert _finding_matches_gold(record, _finding("unsupported_claim",
                                                  "Widget is good")) is False
    assert _finding_matches_gold(record, _finding("citation_mismatch",
                                                  "FAB-1234")) is False


def test_build_pool_groups_matched_clean_and_other(tmp_path):
    records = {
        "dev-r1": _record("dev-r1", "seeded", "unsupported_claim", ["FAB-1234"]),
        "dev-r2": _record("dev-r2", "seeded", "citation_mismatch", ["Wrong Title"]),
        "dev-r3": _record("dev-r3", "clean"),
    }
    payload = {
        "meta": {"split": "dev"},
        "rows": [
            {"record_id": "dev-r1", "findings_a": [
                _finding("unsupported_claim", "FAB-1234 claim is unsupported")],
             "findings_b": []},
            {"record_id": "dev-r2", "findings_a": [],
             "findings_b": [_finding("citation_mismatch", "other citation quote"),
                            _finding("citation_mismatch", "Wrong Title mismatch")]},
            {"record_id": "dev-r3", "findings_a": [
                _finding("citation_mismatch", "some finding")], "findings_b": []},
        ],
    }
    path = tmp_path / "eval.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    pool = build_pool(records, [path])
    assert [item["group"] for item in pool] == [
        "gold_matched", "other_seeded", "gold_matched", "clean"]
    assert len(pool) == 4


def test_sample_pool_is_stratified_and_deterministic():
    pool = []
    for group, count in (("gold_matched", 5), ("clean", 5), ("other_seeded", 20)):
        for index in range(count):
            pool.append({
                "split": "dev", "record_id": f"{group}-{index}", "case_id": "x",
                "role": "seeded", "class": "unsupported_claim",
                "kind": "unsupported_claim", "claim": f"claim {index}",
                "group": group,
            })
    first = sample_pool(pool, 9)
    second = sample_pool(list(reversed(pool)), 9)
    assert len(first) == 9
    assert [item["record_id"] for item in first] == [
        item["record_id"] for item in second]
    groups = [item["group"] for item in first]
    assert groups.count("gold_matched") >= 1
    assert groups.count("clean") >= 1
    assert groups.count("other_seeded") >= 1
