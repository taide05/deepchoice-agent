"""B3 v2 focused review agents: evidence/gap grounding and decision consistency.

These agents do not rewrite the report. Each returns structured findings that the
review pipeline can turn into corrections:

* ``EvidenceGapReviewerAgent`` checks decisive claims against the shared evidence
  registry and the recorded retrieval gaps (``empty_sources`` /
  ``partial_failures``), covering the v1 blind spots ``retrieval_gap_as_fact`` and
  (partially) ``citation_mismatch`` plus ``unsupported_claim``.
* ``DecisionConsistencyReviewerAgent`` checks the report against the declared
  constraints and the structured decision record (ranked options, trade-offs,
  recorded conflicts), covering ``conflict_contradiction``,
  ``reversed_comparison`` and ``constraint_violation``.

Finding schema (JSON, validated and bounded):
    {"findings": [{"claim": "...", "kind": "<allowed kind>",
                   "evidence_ref": "source title / gap record / conflict id",
                   "why": "...", "confidence": "low|medium|high"}]}

An empty findings list is a valid result. The agents are wired into the live
review pipeline behind the ``REVIEW_V2_AGENTS`` flag (default off) with a
deterministic rule gate in ``self_reviewer._precision_gate``; the offline pilot
results are in ``docs/increment/B3-review-report.md``.
"""
from __future__ import annotations

import json

from ..utils.llm import call_model, summarize_usage

EVIDENCE_KINDS = ("unsupported_claim", "citation_mismatch", "retrieval_gap_as_fact")
DECISION_KINDS = ("conflict_contradiction", "reversed_comparison",
                  "constraint_violation")
ALL_KINDS = EVIDENCE_KINDS + DECISION_KINDS
MAX_FINDINGS = 6
MAX_CLAIM_CHARS = 400
MAX_REF_CHARS = 200
MAX_WHY_CHARS = 400
EVIDENCE_BUDGET_CHARS = 12_000

_EVIDENCE_PROMPT = """You are an evidence-grounding reviewer for a technology-selection
research report. You do not rewrite the report; you report concrete claims that are
not supported by the stored evidence or that misuse the recorded retrieval gaps.

Task question: {query}
Declared constraints: {constraints}
Declared candidates: {candidates}

Recorded retrieval gaps (these sources were NOT retrieved; anything asserted from
them is not evidence):
{gaps}

Stored evidence registry (title | url | visible stored body; only these may support
claims):
{evidence}

Report under review:
---
{report}
---

Find at most {max_findings} decisive claims with one of these kinds:
- "unsupported_claim": a decisive fact/threshold/number that no stored body states.
- "citation_mismatch": a citation label that points to a source whose stored body
  does not support the cited claim.
- "retrieval_gap_as_fact": a claim/content asserted from a source that was recorded
  as not retrieved (gap), presented as verified product fact.

Only report claims that matter for the decision. For each finding give the exact
claim text (short), the kind, the evidence reference (source title or gap record
you checked) and a one-sentence why. If nothing qualifies, return an empty list.

Return JSON only: {{"findings": [{{"claim": "...", "kind": "...",
"evidence_ref": "...", "why": "...", "confidence": "low|medium|high"}}]}}"""

_DECISION_PROMPT = """You are a decision-consistency reviewer for a technology-selection
research report. You do not rewrite the report; you report claims that contradict the
report's own structured decision record or the declared constraints.

Task question: {query}
Declared constraints: {constraints}
Declared candidates: {candidates}

Structured decision record (this is the state the report is supposed to describe):
winner: {winner}
decision_status: {decision_status}
ranked_options: {ranked_options}
trade_offs: {trade_offs}
conflicts (claim_a / claim_b / recorded resolution):
{conflicts}

Report under review:
---
{report}
---

Find at most {max_findings} decisive claims with one of these kinds:
- "conflict_contradiction": the report resolves a conflict in a direction the
  recorded resolution does not support (e.g. declares a winner for a conflict
  recorded as unresolved/partial).
- "reversed_comparison": the report reverses a comparison direction relative to
  ranked_options/trade_offs.
- "constraint_violation": a recommendation or fabricated requirement violates a
  declared constraint.

Only report claims that matter for the decision. For each finding give the exact
claim text (short), the kind, the structured record reference (option/trade-off/
conflict id) and a one-sentence why. If nothing qualifies, return an empty list.

Return JSON only: {{"findings": [{{"claim": "...", "kind": "...",
"evidence_ref": "...", "why": "...", "confidence": "low|medium|high"}}]}}"""


def _compact(value, limit: int = 0) -> str:
    text = " ".join(str(value or "").split())
    if limit and len(text) > limit:
        return text[:limit - 1] + "…"
    return text


def _evidence_block(state: dict) -> str:
    from ..agents.conclusion_synthesizer import build_source_registry
    from ..utils.candidate_identity import (
        evidence_focus_terms_for_state, shared_evidence_package)

    registry = build_source_registry(state.get("evidence_chains") or [])
    package = shared_evidence_package(
        registry["entries"],
        focus_terms=evidence_focus_terms_for_state(state),
        budget_chars=EVIDENCE_BUDGET_CHARS)
    lines: list[str] = []
    for entry in registry["entries"]:
        view = package["views"].get(entry["number"])
        if view is None:
            continue
        body = _compact(view.get("text"), 900)
        lines.append(f"- [{entry['number']}] {_compact(entry.get('title'), 120)} | "
                     f"{_compact(entry.get('url'), 160)} | body: {body}")
    return "\n".join(lines) or "(no stored bodies)"


def _gap_block(state: dict) -> str:
    lines: list[str] = []
    for item in state.get("empty_sources") or []:
        if isinstance(item, dict):
            lines.append(f"- source={_compact(item.get('source'), 80)}; "
                         f"reason={_compact(item.get('reason'), 120)} (nothing retrieved)")
        else:
            lines.append(f"- source={_compact(item, 120)} (nothing retrieved)")
    for item in state.get("partial_failures") or []:
        if isinstance(item, dict):
            lines.append(f"- partial: source={_compact(item.get('source'), 80)}; "
                         f"error={_compact(item.get('error'), 120)}")
        else:
            lines.append(f"- partial: {_compact(item, 120)}")
    return "\n".join(lines) or "(no recorded gaps)"


def _decision_blocks(state: dict) -> dict:
    recommendation = state.get("final_recommendation") or {}
    conflicts = state.get("conflicts") or []
    conflict_lines = []
    for index, conflict in enumerate(conflicts[:6], 1):
        if not isinstance(conflict, dict):
            continue
        conflict_lines.append(
            f"- conflict {index}: claim_a={_compact(conflict.get('claim_a'), 160)}; "
            f"claim_b={_compact(conflict.get('claim_b'), 160)}; "
            f"resolution={_compact(conflict.get('resolution'), 60)}; "
            f"difference={_compact(conflict.get('difference_explanation'), 160)}")
    return {
        "winner": _compact(recommendation.get("winner"), 120) or "(none)",
        "decision_status": _compact(recommendation.get("decision_status"), 60) or "(none)",
        "ranked_options": json.dumps(recommendation.get("ranked_options") or [],
                                     ensure_ascii=False)[:2_500],
        "trade_offs": json.dumps(recommendation.get("trade_offs") or [],
                                 ensure_ascii=False)[:2_500],
        "conflicts": "\n".join(conflict_lines) or "(no recorded conflicts)",
    }


def normalize_findings(payload, allowed_kinds: tuple[str, ...] = ALL_KINDS) -> list[dict]:
    """Validate and bound the model's findings; never raises on bad payloads."""
    if not isinstance(payload, dict):
        return []
    raw = payload.get("findings")
    if not isinstance(raw, list):
        return []
    findings: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        claim = _compact(item.get("claim"), MAX_CLAIM_CHARS)
        kind = _compact(item.get("kind"), 60)
        if not claim or kind not in allowed_kinds:
            continue
        confidence = _compact(item.get("confidence"), 20).lower()
        findings.append({
            "claim": claim,
            "kind": kind,
            "evidence_ref": _compact(item.get("evidence_ref"), MAX_REF_CHARS),
            "why": _compact(item.get("why"), MAX_WHY_CHARS),
            "confidence": confidence if confidence in {"low", "medium", "high"}
            else "medium",
        })
        if len(findings) >= MAX_FINDINGS:
            break
    return findings


def _findings_text(findings: list[dict]) -> str:
    return json.dumps(findings, ensure_ascii=False)


class EvidenceGapReviewerAgent:
    """Agent A: find claims unsupported by stored evidence / misusing gaps."""

    tag = "review_v2_evidence"
    product_name = "review_v2_evidence"

    async def run(self, state: dict) -> dict:
        task = state.get("task") or {}
        prompt = _EVIDENCE_PROMPT.format(
            query=_compact(task.get("query"), 400),
            constraints="; ".join(str(item) for item in task.get("constraints") or []) or "-",
            candidates=", ".join(str(item) for item in task.get("candidate_techs") or []),
            gaps=_gap_block(state),
            evidence=_evidence_block(state),
            report=str(state.get("report") or ""),
            max_findings=MAX_FINDINGS,
        )
        usage: list[dict] = []
        payload = await call_model(
            [{"role": "user", "content": prompt}], model="deepseek-flash",
            response_format="json", tag=self.tag, usage=usage)
        findings = normalize_findings(payload, EVIDENCE_KINDS)
        return {
            "findings": findings,
            "findings_text": _findings_text(findings),
            "parse_ok": bool(findings) or (isinstance(payload, dict)
                                           and isinstance(payload.get("findings"), list)),
            "token_usage": list(state.get("token_usage") or [])
            + [summarize_usage(self.tag, usage)],
        }


class DecisionConsistencyReviewerAgent:
    """Agent B: find claims contradicting the structured decision record."""

    tag = "review_v2_decision"
    product_name = "review_v2_decision"

    async def run(self, state: dict) -> dict:
        task = state.get("task") or {}
        blocks = _decision_blocks(state)
        prompt = _DECISION_PROMPT.format(
            query=_compact(task.get("query"), 400),
            constraints="; ".join(str(item) for item in task.get("constraints") or []) or "-",
            candidates=", ".join(str(item) for item in task.get("candidate_techs") or []),
            report=str(state.get("report") or ""),
            max_findings=MAX_FINDINGS,
            **blocks,
        )
        usage: list[dict] = []
        payload = await call_model(
            [{"role": "user", "content": prompt}], model="deepseek-flash",
            response_format="json", tag=self.tag, usage=usage)
        findings = normalize_findings(payload, DECISION_KINDS)
        return {
            "findings": findings,
            "findings_text": _findings_text(findings),
            "parse_ok": bool(findings) or (isinstance(payload, dict)
                                           and isinstance(payload.get("findings"), list)),
            "token_usage": list(state.get("token_usage") or [])
            + [summarize_usage(self.tag, usage)],
        }
