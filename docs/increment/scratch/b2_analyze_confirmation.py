"""B2 confirmation analysis: 24 disjoint cases at the 32k default + two judge passes."""
from __future__ import annotations

import json
import pathlib
import statistics
from collections import Counter

SCRATCH = pathlib.Path(__file__).resolve().parent
RUNS = SCRATCH / "b2-confirmation-runs.json"
PASS1 = SCRATCH / "b2-confirmation-review-pass1.json"
PASS2 = SCRATCH / "b2-confirmation-review-pass2.json"
OUT = SCRATCH / "b2-confirmation-analysis.json"


def _load(path: pathlib.Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def main() -> None:
    runs = _load(RUNS)["runs"]
    pass1_rows = {row["case_id"]: row for row in _load(PASS1)["rows"]}
    pass2_rows = {row["case_id"]: row for row in _load(PASS2)["rows"]}

    evidence = [run["evidence"] for run in runs]
    tokens = [run["tokens"] for run in runs]
    replay = {
        "runs": len(runs),
        "tokens_total": sum(tokens),
        "tokens_mean": round(statistics.mean(tokens), 1),
        "tokens_min": min(tokens),
        "tokens_max": max(tokens),
        "visible_ratio_mean": round(statistics.mean(
            item["visible_ratio"] for item in evidence), 3),
        "visible_ratio_min": round(min(item["visible_ratio"] for item in evidence), 3),
        "fully_included_runs": sum(1 for item in evidence
                                   if item["visible_ratio"] >= 0.9999),
        "omitted_sources_mean": round(statistics.mean(
            item["omitted_sources"] for item in evidence), 1),
        "decision_status": dict(Counter(run["decision_status"] for run in runs)),
        "confidence": dict(Counter(run["confidence"] for run in runs)),
        "report_chars_mean": round(statistics.mean(
            run["report_chars"] for run in runs), 1),
        "citations_mean": round(statistics.mean(
            run["report_source_citations"] for run in runs), 1),
        "truncated_cases": [
            {"case_id": run["case_id"],
             "visible_ratio": run["evidence"]["visible_ratio"]}
            for run in runs if run["evidence"]["visible_ratio"] < 0.9999],
    }

    def aggregate(rows: list[dict]) -> dict:
        judged = [row for row in rows if row.get("judge_ok")]
        return {
            "n": len(rows),
            "judged": len(judged),
            "evidence_calibrated_rate": round(sum(
                1 for row in judged if row.get("evidence_calibrated"))
                / len(judged), 3) if judged else None,
            "c4_rate": round(sum(1 for row in judged
                                 if row.get("critical_error_c4")) / len(judged), 3)
            if judged else None,
            "mean_unsupported_claims": round(statistics.mean(
                row.get("unsupported_claim_count") or 0 for row in judged), 2)
            if judged else None,
            "answers_question_rate": round(sum(
                1 for row in judged if row.get("answers_question"))
                / len(judged), 3) if judged else None,
            "conditions_rate": round(sum(
                1 for row in judged if row.get("conditions_and_gaps_stated"))
                / len(judged), 3) if judged else None,
            "structural_grade": dict(Counter(
                row.get("structural_grade") for row in rows)),
        }

    common = sorted(set(pass1_rows) & set(pass2_rows))
    agreement = {
        "paired_reports": len(common),
        "calibrated_agree": sum(
            1 for case in common
            if pass1_rows[case].get("evidence_calibrated")
            == pass2_rows[case].get("evidence_calibrated")),
        "c4_agree": sum(
            1 for case in common
            if pass1_rows[case].get("critical_error_c4")
            == pass2_rows[case].get("critical_error_c4")),
        "unsupported_equal": sum(
            1 for case in common
            if pass1_rows[case].get("unsupported_claim_count")
            == pass2_rows[case].get("unsupported_claim_count")),
        "judge_tokens_pass1": _load(PASS1)["meta"]["judge_tokens"],
        "judge_tokens_pass2": _load(PASS2)["meta"]["judge_tokens"],
    }
    agreement["calibrated_agreement_rate"] = round(
        agreement["calibrated_agree"] / len(common), 3) if common else None
    agreement["c4_agreement_rate"] = round(
        agreement["c4_agree"] / len(common), 3) if common else None
    agreement["unsupported_equal_rate"] = round(
        agreement["unsupported_equal"] / len(common), 3) if common else None

    report = {
        "replay": replay,
        "review": {
            "pass1": aggregate(list(pass1_rows.values())),
            "pass2": aggregate(list(pass2_rows.values())),
            "agreement": agreement,
        },
    }
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=1))
    print("\nwritten:", OUT)


if __name__ == "__main__":
    main()
