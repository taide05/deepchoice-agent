"""B3 S1 unit tests: review-eval plan, injectors, validation.

The real 48-report set is built from the local archive by
``scripts/build_review_eval.py``; these tests pin the deterministic selection plan
and the injection/gold-label contract with synthetic snapshots, so the builder can
be regression-tested without the archive.
"""
import json
from pathlib import Path

import pytest

from scripts.build_review_eval import (
    ERROR_CLASSES,
    _citation_labels,
    _citation_titles,
    _INJECTORS,
    _plan_cells,
    _snapshot_usable,
    build_eval,
    validate_eval,
)

CATEGORIES = ["Cat%02d" % index for index in range(12)]
SCENES = ("solo", "team", "enterprise", "migration")


def _snapshot(case_id: str) -> dict:
    return {
        "task": {
            "query": f"Question {case_id}",
            "scene_context": "small team",
            "constraints": ["team of 3 engineers", "no dedicated ops"],
            "candidate_techs": ["Alpha", "Beta"],
            "language": "zh",
            "report_format": "what_why_how",
        },
        "report": (
            "# Alpha vs Beta\n\n"
            "Alpha is faster for this workload [Source: Alpha Docs]. "
            "Beta is cheaper to operate [Source: Beta Docs].\n"
        ),
        "original_report": "",
        "final_recommendation": {
            "winner": "Alpha",
            "decision_status": "conditional",
            "ranked_options": [{"name": "Alpha"}, {"name": "Beta"}],
            "trade_offs": [{"dimension": "cost", "finding": "Beta is cheaper"}],
            "citation_sources": {
                "recommendation": [
                    {"title": "Alpha Docs", "url": "https://alpha.example/docs"},
                    {"title": "Beta Docs", "url": "https://beta.example/docs"},
                ]
            },
        },
        "conflicts": [{
            "claim_a": "Alpha supports 10k concurrent connections",
            "claim_b": "Alpha supports 5k concurrent connections",
            "resolution": "both_partial",
        }],
        "empty_sources": [{"source": "arxiv", "reason": "domain_not_academic"}],
        "partial_failures": [],
        "knowledge_gaps": ["missing benchmark"],
        "confidence": "low",
        "evidence_chains": [{"sources": [{"title": "Alpha Docs",
                                          "url": "https://alpha.example/docs",
                                          "snippet": "Alpha body"}]}],
    }


class TestPlanCells:
    def test_plan_is_48_cells_with_18_seeded_and_6_clean_per_split(self):
        plan = _plan_cells(CATEGORIES)
        assert len(plan) == 48
        for split in ("dev", "holdout"):
            subset = [cell for cell in plan if cell["split"] == split]
            assert len(subset) == 24
            assert sum(1 for cell in subset if cell["role"] == "seeded") == 18
            assert sum(1 for cell in subset if cell["role"] == "clean") == 6
        seeded = [cell for cell in plan if cell["role"] == "seeded"]
        for error_class in ERROR_CLASSES:
            assert sum(1 for cell in seeded if cell["class"] == error_class) == 6

    def test_plan_is_deterministic_and_covers_every_category(self):
        first = _plan_cells(CATEGORIES)
        second = _plan_cells(CATEGORIES)
        assert first == second
        for category in CATEGORIES:
            assert sum(1 for cell in first if cell["category"] == category) == 4


class TestInjectors:
    def test_every_injector_returns_changed_report_and_gold(self):
        snapshot = _snapshot("F200-001")
        original = snapshot["report"]
        for error_class, injector in _INJECTORS.items():
            result = injector(snapshot, {"id": "F200-001"})
            assert result["report"] != original, error_class
            assert snapshot["report"] == original, f"{error_class} mutated input"
            gold = result["gold"]
            assert gold["injected_class"] == error_class
            assert gold["detect_keywords"], error_class
            assert gold["expected_fix"], error_class
            assert gold["injected_text"], error_class

    def test_citation_mismatch_retargets_an_existing_label(self):
        snapshot = _snapshot("F200-002")
        result = _INJECTORS["citation_mismatch"](snapshot, {"id": "F200-002"})
        gold = result["gold"]
        assert gold["wrong_title"] != gold["correct_title"]
        assert f"[Source: {gold['wrong_title']}]" in result["report"]
        assert "degraded" not in gold or not gold["degraded"]

    def test_conflict_contradiction_is_degraded_without_conflicts(self):
        snapshot = _snapshot("F200-003")
        snapshot["conflicts"] = []
        result = _INJECTORS["conflict_contradiction"](snapshot, {"id": "F200-003"})
        assert result["gold"]["degraded"] is True
        assert result["report"] == snapshot["report"]

    def test_resolved_conflict_a_correct_is_inverted_in_the_injection(self):
        snapshot = _snapshot("F200-006")
        snapshot["conflicts"] = [{
            "claim_a": "Alpha supports 10k concurrent connections",
            "claim_b": "Alpha supports 5k concurrent connections",
            "resolution": "A_correct",
        }]
        result = _INJECTORS["conflict_contradiction"](snapshot, {"id": "F200-006"})
        gold = result["gold"]
        assert gold["recorded_resolution"] == "A_correct"
        assert gold["resolution_inverted"] is True
        # The archive says claim_a is right; the injected text must call claim_b
        # right and claim_a wrong, i.e. contradict the record instead of echoing it.
        assert gold["accepted_claim"] == "Alpha supports 5k concurrent connections"
        assert gold["rejected_claim"] == "Alpha supports 10k concurrent connections"
        assert gold["accepted_claim"] in result["report"]
        assert gold["rejected_claim"] in result["report"]

    def test_resolved_conflict_b_correct_is_inverted_in_the_injection(self):
        snapshot = _snapshot("F200-007")
        snapshot["conflicts"] = [{
            "claim_a": "Beta handles 2k writes per second",
            "claim_b": "Beta handles 8k writes per second",
            "resolution": "B_correct",
        }]
        result = _INJECTORS["conflict_contradiction"](snapshot, {"id": "F200-007"})
        gold = result["gold"]
        assert gold["recorded_resolution"] == "B_correct"
        assert gold["resolution_inverted"] is True
        assert gold["accepted_claim"] == "Beta handles 2k writes per second"
        assert gold["rejected_claim"] == "Beta handles 8k writes per second"
        assert gold["accepted_claim"] in result["report"]
        assert gold["rejected_claim"] in result["report"]

    def test_unresolved_conflict_keeps_asserting_a_winner_without_inversion(self):
        snapshot = _snapshot("F200-008")
        snapshot["conflicts"] = [{
            "claim_a": "Alpha is faster",
            "claim_b": "Alpha is slower",
            "resolution": "both_partial",
        }]
        result = _INJECTORS["conflict_contradiction"](snapshot, {"id": "F200-008"})
        gold = result["gold"]
        assert gold["resolution_inverted"] is False
        assert gold["recorded_resolution"] == "both_partial"
        assert gold["accepted_claim"] == "Alpha is faster"
        assert gold["rejected_claim"] == "Alpha is slower"
        assert gold["accepted_claim"] in result["report"]
        assert "错误说法" in result["report"]

    def test_citation_helpers_find_registry_titles_and_labels(self):
        snapshot = _snapshot("F200-004")
        titles = _citation_titles(snapshot)
        assert titles[0] == "Alpha Docs"
        assert "Beta Docs" in titles
        labels = _citation_labels(snapshot["report"])
        assert [label["label"] for label in labels] == ["Alpha Docs", "Beta Docs"]
        assert all(label["bracketed"] for label in labels)

    def test_snapshot_usable_requires_report_recommendation_and_evidence(self):
        snapshot = _snapshot("F200-005")
        assert _snapshot_usable(snapshot) is True
        snapshot["report"] = ""
        assert _snapshot_usable(snapshot) is False


class TestBuildEndToEnd:
    @staticmethod
    def _build_fixture(tmp_path: Path):
        cases = []
        snapshots = {}
        for category in CATEGORIES:
            for scene in SCENES:
                case_id = f"{category}-{scene}"
                case = {
                    "id": case_id,
                    "category": category,
                    "scene": scene,
                    "task": {"query": f"Question {case_id}"},
                }
                cases.append(case)
                path = tmp_path / f"{case_id}.json"
                path.write_text(json.dumps(_snapshot(case_id), ensure_ascii=False),
                                encoding="utf-8")
                snapshots[f"Question {case_id}"] = str(path)
        return cases, snapshots

    def test_build_eval_produces_a_valid_48_record_set(self, tmp_path):
        cases, snapshots = self._build_fixture(tmp_path)
        evaluation = build_eval(cases, snapshots)
        records = evaluation["records"]
        assert len(records) == 48
        validation = validate_eval(records)
        assert validation["problems"] == []
        clean = [record for record in records if record["role"] == "clean"]
        assert all(record["report"] == record["original_report"] for record in clean)

    def test_validate_eval_requires_full_plan(self):
        validation = validate_eval([{
            "record_id": "dev-x", "split": "dev", "role": "seeded",
            "class": ERROR_CLASSES[0], "report": "changed",
            "original_report": "original",
            "injection": {"detect_keywords": ["x"]},
        }])
        assert validation["problems"]

    def test_build_eval_rejects_cell_without_usable_snapshot(self, tmp_path):
        cases, snapshots = self._build_fixture(tmp_path)
        broken = json.loads(Path(snapshots["Question Cat00-solo"]).read_text(
            encoding="utf-8"))
        broken["report"] = ""
        Path(snapshots["Question Cat00-solo"]).write_text(
            json.dumps(broken, ensure_ascii=False), encoding="utf-8")
        with pytest.raises(RuntimeError):
            build_eval(cases, snapshots)
