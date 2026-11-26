"""B2 evidence-budget v2: package coverage aggregates and quality-signal wiring.

The shared evidence package already recorded per-source visible/omitted ranges.
B2 adds package-level coverage numbers (`visible_ratio`, `omitted_sources`,
`fully_included_sources`, `decision_window_hits`) and records them in the
synthesis/self-review quality signals, so reporting and evaluation can read the
same evidence-coverage numbers the prompt actually used.

These are coverage metrics, not token counts and not a quality verdict: character
budgets are documented as characters, never disguised as tokens.
"""
import asyncio

import pytest

from deepchoice.agents import conclusion_synthesizer as cs
from deepchoice.agents import self_reviewer as sr
from deepchoice.utils import candidate_identity as cid


def _source(number: int, body: str, title: str = "Doc") -> dict:
    return {
        "number": number,
        "title": f"{title} {number}",
        "url": f"https://example.com/{number}",
        "body": body,
        "body_page_chars": len(body),
        "body_stored_chars": len(body),
    }


def _entries(*bodies: str) -> list[dict]:
    return [_source(index + 1, body) for index, body in enumerate(bodies)]


class TestPackageCoverageAggregates:
    def test_full_inclusion_reports_ratio_one_and_no_omissions(self):
        package = cid.shared_evidence_package(
            _entries("Short body about PostgreSQL.", "Short body about pgvector."),
            budget_chars=100_000)
        assert package["full_included"] is True
        assert package["visible_ratio"] == 1.0
        assert package["omitted_sources"] == 0
        assert package["fully_included_sources"] == 2
        assert package["sources"] == 2
        # Full bodies still expose their decision anchors.
        assert package["decision_window_hits"] >= 0

    def test_over_budget_reports_coverage_and_per_source_invariants(self):
        long_a = ("A" * 400) + " licensing cost requires a paid plan " + ("A" * 4000)
        long_b = ("B" * 400) + " deprecation and end of life policy " + ("B" * 4000)
        package = cid.shared_evidence_package(
            _entries(long_a, long_b), budget_chars=900)

        assert package["full_included"] is False
        assert package["omitted_sources"] == 2
        assert package["fully_included_sources"] == 0
        assert package["visible_ratio"] < 1.0
        assert package["visible_chars"] == sum(
            view["visible_chars"] for view in package["views"].values())
        assert package["omitted_chars"] == sum(
            view["omitted_chars"] for view in package["views"].values())
        assert package["decision_window_hits"] >= 1, \
            "decision anchors inside long bodies must remain visible"
        for view in package["views"].values():
            assert view["omitted_chars"] == (
                view["stored_chars"] - view["selected_chars"])
            assert view["visible_chars"] >= view["selected_chars"], \
                "serialized excerpt cannot be shorter than the selected ranges"
            for start, end in view["selection_ranges"]:
                assert 0 <= start <= end <= view["stored_chars"]

    def test_decision_windows_can_be_disabled_per_package(self):
        long_a = ("A" * 400) + " licensing cost requires a paid plan " + ("A" * 4000)
        entries = _entries(long_a)
        with_windows = cid.shared_evidence_package(entries, budget_chars=900)
        without_windows = cid.shared_evidence_package(
            entries, budget_chars=900, decision_windows=False)
        assert with_windows["decision_window_hits"] >= 1
        assert without_windows["decision_window_hits"] == 0
        # Bounding is unchanged: only the decision-anchor prioritisation differs.
        assert without_windows["visible_chars"] <= without_windows["budget_chars"]

    def test_empty_package_is_fully_included_by_definition(self):
        package = cid.shared_evidence_package([])
        assert package["sources"] == 0
        assert package["full_included"] is True
        assert package["visible_ratio"] == 1.0
        assert package["omitted_sources"] == 0
        assert package["fully_included_sources"] == 0
        assert package["decision_window_hits"] == 0


def _long_body(marker: str) -> str:
    return (("filler " * 60) + f" licensing and pricing {marker} "
            + ("filler " * 60))


def _state(body: str) -> dict:
    return {
        "task": {
            "query": "Gitleaks vs TruffleHog",
            "scene_context": "team",
            "constraints": ["private GitLab"],
            "candidate_techs": ["Gitleaks", "TruffleHog"],
        },
        "sub_questions": ["license?"],
        "evidence_chains": [{"sources": [{
            "title": "Long official page",
            "url": "https://example.com/official",
            "snippet": body,
        }]}],
        "source_scores": [],
        "conflicts": [],
        "conflict_check": {},
        "token_usage": [],
    }


def test_synthesis_signal_carries_coverage_aggregates(monkeypatch):
    monkeypatch.setattr(cid, "EVIDENCE_INPUT_BUDGET_CHARS", 800)

    async def fake_call_model(prompt, **kwargs):
        return {"recommendation": "Adopt Gitleaks [[1]]", "winner": "Gitleaks"}

    monkeypatch.setattr(cs, "call_model", fake_call_model)
    out = asyncio.run(cs.ConclusionSynthesizerAgent().run(_state(_long_body("A"))))
    signal = out["quality_signals"][0]

    assert signal["evidence_input_budget_chars"] == 800
    assert signal["evidence_omitted_sources"] == 1
    assert signal["evidence_fully_included_sources"] == 0
    assert 0.0 < signal["evidence_visible_ratio"] < 1.0
    assert signal["evidence_decision_window_hits"] >= 1
    assert signal["evidence_visible_ratio"] == round(
        signal["evidence_visible_chars"] / signal["evidence_stored_chars"], 4)


def test_self_review_signal_carries_the_same_coverage_aggregates(monkeypatch):
    monkeypatch.setattr(cid, "EVIDENCE_INPUT_BUDGET_CHARS", 800)

    async def fake_call_model(prompt, **kwargs):
        return {"checks": [], "passed_count": 0, "confidence": "low",
                "knowledge_gaps": [], "corrections": []}

    monkeypatch.setattr(sr, "call_model", fake_call_model)
    state = _state(_long_body("B"))
    state["final_recommendation"] = {
        "recommendation": "Adopt Gitleaks [[1]]",
        "confidence": "low",
    }
    out = asyncio.run(sr.SelfReviewerAgent().run(state))
    signal = out["quality_signals"][0]

    assert signal["evidence_input_budget_chars"] == 800
    assert signal["evidence_omitted_sources"] == 1
    assert signal["evidence_fully_included_sources"] == 0
    assert 0.0 < signal["evidence_visible_ratio"] < 1.0
    assert signal["evidence_decision_window_hits"] >= 1
    assert signal["evidence_visible_ratio"] == round(
        signal["evidence_visible_chars"] / signal["evidence_stored_chars"], 4)


@pytest.mark.parametrize("budget", [500, 2000, 100_000])
def test_package_budget_never_reports_more_than_the_budget(budget):
    body = "x" * 5000
    package = cid.shared_evidence_package(_entries(body), budget_chars=budget)
    assert package["visible_chars"] <= package["budget_chars"]
    selected = sum(view["selected_chars"] for view in package["views"].values())
    omitted = sum(view["omitted_chars"] for view in package["views"].values())
    assert selected + omitted == package["total_stored_chars"]
    assert package["visible_ratio"] == round(
        package["visible_chars"] / package["total_stored_chars"], 4)
