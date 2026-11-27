# Local-only scratch evidence (never committed)

`docs/increment/scratch/` mixes two kinds of files:

- **Committed**: small summaries and scripts that the B0–B3 reports cite
  (`b0_feasibility.json`, `b2-evidence-budget-dryrun.json`, `b2-evidence-budget-full-summary.json`,
  `b2-report-review*.json`, `b3-review-eval-summary.json`, `b3-v1-gap-audit-summary.json`,
  `b3-v2-dev-eval-summary.json`, `b3-v2-holdout-eval-summary.json`,
  `b3-v2-finding-precision.json`, `b3-primary-keyword-audit.json`, `b2-confirmation-*`
  summaries, and the `*.py` analysis scripts). The v2 summaries are regenerated offline by
  `scripts/rescore_review_v2_eval.py` from the saved findings (no model call); the same run
  rewrites the local-only result JSONs and writes `b3-primary-keyword-audit.json`.
- **Local only** (git-ignored, regenerable): large JSON/PDF-like artifacts kept for
  reproduction on this machine. They are deliberately not committed (size and content:
  they contain full archived reports or snapshot scans).

## Local-only files

| File | Size | What it is | How to regenerate |
|---|---:|---|---|
| `b0_snapshot_audit.json` | ~2.4 MB | Full scan/audit of 1,536 archived snapshots | `python docs/increment/scratch/b0_snapshot_audit.py` |
| `b2-evidence-budget-full.json` | ~1.8 MB | 48-run B2 replay with full reports/signals | `pwsh -Command "... scripts/eval_evidence_budget.py --live --sample-per-category 1 --budgets 12000,24000,32000,48000 --concurrency 3 --token-cap 3500000"` |
| `b2-repeat-cells.json` | ~0.46 MB | 12-run B2 repeat cells with reports | `scripts/eval_evidence_budget.py --live --cases F200-001,F200-101 --budgets 12000,32000 --repeats 3` |
| `b2-snapshot-index.json` / `b2-confirmation-index.json` | small | Query → latest snapshot path caches | deleted automatically and rebuilt by the eval scripts |
| `b2-confirmation-runs.json` | ~0.9 MB | 24 disjoint-case confirmation replay (32k) | `scripts/eval_evidence_budget.py --live --cases ... --budgets 32000` |
| `b3-review-eval-full.json` | ~5.5 MB | 48-report B3 eval set with full reports + gold labels | `python scripts/build_review_eval.py` |
| `b3-snapshot-index.json` | small | Query → snapshot path cache for B3 | rebuilt by `build_review_eval.py` |
| `b3-v1-gap-audit.json` / `b3-v1-gap-audit-holdout.json` | ~0.27 / 0.23 MB | v1 dev/holdout reviews with captured raw payloads | `scripts/run_review_eval.py --live --split dev|holdout` |
| `b3-v2-dev-eval.json` / `b3-v2-holdout-eval.json` | ~0.25 / 0.25 MB | v2 findings on dev/holdout | `scripts/run_review_v2_eval.py --live --split dev|holdout`, then `scripts/rescore_review_v2_eval.py` to rebuild the offline metrics/summary |

Committed summaries (same directory) hold the aggregates and per-record metrics without the
large report/payload bodies.

## Cleanup

Safe to delete any local-only file above; the committed summary and the report remain valid,
and the scripts can rebuild the full file if a later step needs it. Stuck sandbox-created
directories (`pytest-tmp*/`, `aclprobe/`) are ignored and can be removed when the shell's ACL
allows it.
