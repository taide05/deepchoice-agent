"""B3 follow-up: v2 review-agent integration behind REVIEW_V2_AGENTS.

The flag is off by default, so the v1 review path is unchanged. When enabled, the
two focused agents run after a usable v1 review and their findings pass the
deterministic precision gate before entering the run state.
"""
import asyncio
import json

from deepchoice.agents import review_v2 as rv
from deepchoice.agents import self_reviewer as sr


def _state(with_evidence=True):
    return {
        "task": {
            "query": "Gitleaks vs TruffleHog for private GitLab",
            "constraints": ["3-person team"],
            "candidate_techs": ["Gitleaks", "TruffleHog"],
            "language": "zh",
            "scene_context": "small team",
        },
        "evidence_chains": [{"sources": [{
            "title": "Gitleaks docs",
            "url": "https://example.com/gitleaks",
            "snippet": "Gitleaks scans git history for secrets.",
        }]}] if with_evidence else [],
        "report": "Gitleaks is faster [Source: Gitleaks docs].",
        "final_recommendation": {
            "winner": "Gitleaks",
            "confidence": "medium",
            "decision_status": "conditional",
            "ranked_options": [{"name": "Gitleaks"}, {"name": "TruffleHog"}],
            "trade_offs": [{"dimension": "speed", "finding": "Gitleaks faster"}],
            "citation_sources": {"recommendation": [
                {"title": "Gitleaks docs", "url": "https://example.com/gitleaks"}]},
        },
        "conflicts": [],
        "empty_sources": [],
        "partial_failures": [],
        "knowledge_gaps": [],
        "confidence": "medium",
        "token_usage": [],
        "quality_signals": [],
    }


def _v1_reply():
    return {
        "checks": [{"item": index, "passed": True, "note": "ok"}
                   for index in range(1, 7)],
        "passed_count": 6,
        "confidence": "medium",
        "knowledge_gaps": [],
        "critical_gaps": [],
        "corrections": [],
    }


def _v2_fake_factory(captured=None):
    async def fake_call_model(prompt, **kwargs):
        content = "\n".join(str(message.get("content", "")) for message in prompt)
        if captured is not None:
            captured.append(content)
        if "evidence-grounding" in content:
            return {"findings": [
                {"claim": "FAB-1 claim", "kind": "unsupported_claim",
                 "evidence_ref": "Gitleaks docs", "why": "no body states FAB-1",
                 "confidence": "medium"},
                {"claim": "wrong citation", "kind": "citation_mismatch",
                 "evidence_ref": "Gitleaks docs", "why": "advisory only",
                 "confidence": "high"},
                {"claim": "gap claim", "kind": "retrieval_gap_as_fact",
                 "evidence_ref": "arxiv gap", "why": "low confidence",
                 "confidence": "low"},
            ]}
        return {"findings": [
            {"claim": "conflict claim", "kind": "conflict_contradiction",
             "evidence_ref": "conflict 1", "why": "recorded both_partial",
             "confidence": "high"},
            {"claim": "reversed claim", "kind": "reversed_comparison",
             "evidence_ref": "", "why": "no ref", "confidence": "medium"},
        ]}

    return fake_call_model


def test_precision_gate_keeps_two_medium_high_findings():
    findings = [
        {"kind": "unsupported_claim", "claim": "A", "evidence_ref": "docs",
         "confidence": "medium"},
        {"kind": "citation_mismatch", "claim": "B", "evidence_ref": "docs",
         "confidence": "high"},
        {"kind": "retrieval_gap_as_fact", "claim": "C", "evidence_ref": "gap",
         "confidence": "low"},
        {"kind": "conflict_contradiction", "claim": "D", "evidence_ref": "c1",
         "confidence": "high"},
        {"kind": "reversed_comparison", "claim": "E", "evidence_ref": "",
         "confidence": "medium"},
    ]
    accepted, rejected = sr._precision_gate(findings)
    assert [item["kind"] for item in accepted] == [
        "unsupported_claim", "conflict_contradiction"]
    assert {item["reason"] for item in rejected} == {
        "advisory_kind", "low_confidence", "missing_evidence_ref"}


def test_precision_gate_caps_and_dedupes():
    findings = [
        {"kind": "unsupported_claim", "claim": f"claim {index}",
         "evidence_ref": "docs", "confidence": "medium"}
        for index in range(5)
    ]
    accepted, rejected = sr._precision_gate(findings)
    assert len(accepted) == sr._V2_ACCEPTED_MAX
    assert [item["reason"] for item in rejected] == ["cap_reached"] * 2
    duplicated = [findings[0], dict(findings[0])]
    accepted, rejected = sr._precision_gate(duplicated)
    assert len(accepted) == 1
    assert rejected[0]["reason"] == "duplicate"


def _run_review(monkeypatch, flag: str, captured=None):
    async def fake_v1_call_model(prompt, **kwargs):
        return _v1_reply()

    monkeypatch.setattr(sr, "call_model", fake_v1_call_model)
    if flag:
        monkeypatch.setenv("REVIEW_V2_AGENTS", flag)
        monkeypatch.setattr(rv, "call_model", _v2_fake_factory(captured))
    else:
        monkeypatch.delenv("REVIEW_V2_AGENTS", raising=False)
    return asyncio.run(sr.SelfReviewerAgent().run(_state()))


def test_flag_off_skips_the_v2_agents(monkeypatch):
    captured: list[str] = []
    out = _run_review(monkeypatch, flag="0", captured=captured)
    assert captured == []
    assert out["review_findings"] == []
    signal = out["quality_signals"][0]
    assert signal["review_v2_enabled"] is False
    assert signal["review_v2_ran"] is False
    assert len(out["token_usage"]) == 1


def test_flag_on_gates_and_stores_findings(monkeypatch):
    captured: list[str] = []
    out = _run_review(monkeypatch, flag="1", captured=captured)
    assert len(captured) == 2, "both review agents must run"
    findings = out["review_findings"]
    assert {item["kind"] for item in findings} == {
        "unsupported_claim", "conflict_contradiction"}
    signal = out["quality_signals"][0]
    assert signal["review_v2_enabled"] is True
    assert signal["review_v2_ran"] is True
    assert signal["review_v2_raw_findings"] == 5
    assert signal["review_v2_accepted"] == 2
    assert signal["review_v2_rejected"] == 3
    assert signal["review_v2_accepted_kinds"] == [
        "unsupported_claim", "conflict_contradiction"]
    assert signal["review_v2_rejected_reasons"] == {
        "advisory_kind": 1, "low_confidence": 1, "missing_evidence_ref": 1}
    # v1 row plus one row per v2 agent.
    assert len(out["token_usage"]) == 3
    assert {row["agent"] for row in out["token_usage"][1:]} == {
        rv.EvidenceGapReviewerAgent.tag, rv.DecisionConsistencyReviewerAgent.tag}


def test_gate_never_promotes_advisory_citation_findings(monkeypatch):
    out = _run_review(monkeypatch, flag="1")
    assert all(item["kind"] != "citation_mismatch"
               for item in out["review_findings"])


def test_findings_are_json_serializable_for_the_snapshot(monkeypatch):
    out = _run_review(monkeypatch, flag="1")
    text = json.dumps(out["review_findings"], ensure_ascii=False)
    assert "review_v2_evidence" in text or "review_v2_decision" in text
