"""B3 v2 focused review-agent tests: prompt contract, validation, findings."""
import asyncio

from deepchoice.agents import review_v2 as rv


def _state():
    return {
        "task": {
            "query": "Gitleaks vs TruffleHog for private GitLab",
            "constraints": ["3-person team", "no dedicated ops"],
            "candidate_techs": ["Gitleaks", "TruffleHog"],
            "scene_context": "small team",
        },
        "evidence_chains": [{"sources": [{
            "title": "Gitleaks docs",
            "url": "https://example.com/gitleaks",
            "snippet": "Gitleaks scans git history for secrets.",
        }]}],
        "empty_sources": [{"source": "arxiv", "reason": "domain_not_academic"}],
        "partial_failures": [],
        "report": "Gitleaks is faster. [Source: Gitleaks docs]",
        "final_recommendation": {
            "winner": "Gitleaks",
            "decision_status": "conditional",
            "ranked_options": [{"name": "Gitleaks"}, {"name": "TruffleHog"}],
            "trade_offs": [{"dimension": "speed", "finding": "Gitleaks faster"}],
        },
        "conflicts": [{
            "claim_a": "Gitleaks supports 10k repos",
            "claim_b": "Gitleaks supports 5k repos",
            "resolution": "both_partial",
            "difference_explanation": "different repo sizes",
        }],
        "token_usage": [],
    }


def test_kind_sets_cover_the_six_error_classes_disjointly():
    assert set(rv.EVIDENCE_KINDS).isdisjoint(rv.DECISION_KINDS)
    assert set(rv.EVIDENCE_KINDS) | set(rv.DECISION_KINDS) == {
        "unsupported_claim", "citation_mismatch", "retrieval_gap_as_fact",
        "conflict_contradiction", "reversed_comparison",
        "constraint_violation"}


def test_normalize_findings_filters_unknown_kinds_and_bounds_fields():
    payload = {"findings": [
        {"claim": "A" * 600, "kind": "unsupported_claim",
         "evidence_ref": "docs", "why": "no source", "confidence": "high"},
        {"claim": "bad kind", "kind": "made_up"},
        {"claim": "", "kind": "citation_mismatch"},
        "not-a-dict",
    ]}
    findings = rv.normalize_findings(payload, rv.EVIDENCE_KINDS)
    assert len(findings) == 1
    assert findings[0]["kind"] == "unsupported_claim"
    assert len(findings[0]["claim"]) <= rv.MAX_CLAIM_CHARS
    assert findings[0]["confidence"] == "high"


def test_normalize_findings_caps_count_and_never_raises():
    payload = {"findings": [
        {"claim": f"claim {index}", "kind": "conflict_contradiction"}
        for index in range(20)]}
    findings = rv.normalize_findings(payload, rv.DECISION_KINDS)
    assert len(findings) == rv.MAX_FINDINGS
    assert rv.normalize_findings(None) == []
    assert rv.normalize_findings({}) == []
    assert rv.normalize_findings({"findings": "no"}) == []


def test_evidence_agent_prompt_carries_task_gaps_evidence_and_report(monkeypatch):
    captured = {}

    async def fake_call_model(prompt, **kwargs):
        captured["prompt"] = "\n".join(
            str(message.get("content", "")) for message in prompt)
        return {"findings": [{
            "claim": "Gitleaks 支持跨区域自动故障转移",
            "kind": "retrieval_gap_as_fact",
            "evidence_ref": "arxiv gap record",
            "why": "该来源未检索到",
            "confidence": "medium",
        }]}

    monkeypatch.setattr(rv, "call_model", fake_call_model)
    out = asyncio.run(rv.EvidenceGapReviewerAgent().run(_state()))
    prompt = captured["prompt"]
    assert "Gitleaks vs TruffleHog" in prompt
    assert "arxiv" in prompt and "nothing retrieved" in prompt
    assert "[1]" in prompt and "Gitleaks docs" in prompt
    assert "Gitleaks is faster" in prompt
    assert out["findings"][0]["kind"] == "retrieval_gap_as_fact"
    assert out["parse_ok"] is True
    assert out["token_usage"][-1]["agent"] == "review_v2_evidence"


def test_decision_agent_prompt_carries_structured_record_and_conflicts(monkeypatch):
    captured = {}

    async def fake_call_model(prompt, **kwargs):
        captured["prompt"] = "\n".join(
            str(message.get("content", "")) for message in prompt)
        return {"findings": [{
            "claim": "冲突已确认 Gitleaks 支持 10k repos",
            "kind": "conflict_contradiction",
            "evidence_ref": "conflict 1",
            "why": "记录为 both_partial",
        }]}

    monkeypatch.setattr(rv, "call_model", fake_call_model)
    out = asyncio.run(rv.DecisionConsistencyReviewerAgent().run(_state()))
    prompt = captured["prompt"]
    assert "winner: Gitleaks" in prompt
    assert "both_partial" in prompt
    assert "3-person team" in prompt
    assert "trade_offs" in prompt
    assert out["findings"][0]["kind"] == "conflict_contradiction"
    assert out["token_usage"][-1]["agent"] == "review_v2_decision"


def test_invalid_payload_still_returns_usage_and_empty_findings(monkeypatch):
    async def fake_call_model(prompt, **kwargs):
        return {}

    monkeypatch.setattr(rv, "call_model", fake_call_model)
    out = asyncio.run(rv.EvidenceGapReviewerAgent().run(_state()))
    assert out["findings"] == []
    assert out["parse_ok"] is False
    assert out["token_usage"]
