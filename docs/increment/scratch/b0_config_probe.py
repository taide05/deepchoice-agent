"""B0 config probe: report the EFFECTIVE evidence-budget configuration only.

Loads configuration through the application's own documented loader
(deepchoice.server.env_config.load_environment -> DEEPCHOICE_ENV_FILE or default
dotenv discovery), then prints ONLY the two non-secret budget values. No secret
value is read into this script's output: it never prints os.environ contents.
"""
from __future__ import annotations


def main() -> None:
    from deepchoice.server.env_config import env_file_path, load_environment

    configured_path = env_file_path()
    loaded = load_environment()
    print(f"explicit_env_file_configured={bool(configured_path)}")
    print(f"load_environment_returned={loaded}")

    from deepchoice.utils.candidate_identity import EVIDENCE_INPUT_BUDGET_CHARS
    from deepchoice.agents.self_reviewer import _self_review_budget_chars

    print(f"EVIDENCE_INPUT_BUDGET_CHARS_effective={EVIDENCE_INPUT_BUDGET_CHARS}")
    self_review = _self_review_budget_chars()
    print(f"SELF_REVIEW_EVIDENCE_BUDGET_CHARS_effective={self_review}")

    # Whether the raw environment defines them (True/False only, value printed above).
    import os
    print(f"EVIDENCE_INPUT_BUDGET_CHARS_in_environment="
          f"{'EVIDENCE_INPUT_BUDGET_CHARS' in os.environ}")
    print(f"SELF_REVIEW_EVIDENCE_BUDGET_CHARS_in_environment="
          f"{'SELF_REVIEW_EVIDENCE_BUDGET_CHARS' in os.environ}")


if __name__ == "__main__":
    main()
