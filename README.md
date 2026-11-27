# DeepChoice

**AI-powered tech-selection research agent** — give it a technology choice question and candidates, and it
retrieves evidence from multiple sources, compares them, and produces a readable, evidence-grounded report
that separates facts, inferences and unknowns.

[![CI](https://github.com/taide05/deepchoice-agent/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/taide05/deepchoice-agent/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.11%2F3.12-blue)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

---

## 中文简介

DeepChoice 是一个基于 Python / LangGraph 的技术选型深度研究 Agent。输入技术选型问题与候选技术后，
它从网页、官方文档、GitHub、arXiv、社区与本地知识库检索证据，完成来源评分、冲突仲裁、证据链组装，
生成带来源引用、区分事实/推断/未知的条件化报告，并在生成后自审。产品入口为 FastAPI 的
`POST /research`，配套 Streamlit 前端，支持进度流、历史记录与 Markdown/PDF 导出。

固定 200 例内部评测：完成 200/200，可用 199/200，决策级 179/200（内部 AI 辅助校准评审，非第三方验收；
详见 [EVALUATION.md](EVALUATION.md)）。

---

## Highlights

- **9-node LangGraph pipeline** — analyze → adapt → retrieve → score → detect conflicts → build evidence
  chains → synthesize → format → self-review.
- **Multi-source evidence** — web search, official documentation (with server-side extraction fallback),
  GitHub, arXiv, community sources and a local knowledge base; source failures and evidence conflicts are
  preserved instead of silently dropped.
- **Grounded reports** — sources are cited; facts, model inferences and unknowns are kept separate; when
  evidence is insufficient the report keeps an explicit gap and gives a conditional recommendation instead
  of inventing a conclusion.
- **Three report formats** — `what_why_how` (decision summary first), `evidence_first`, and a comparison
  matrix; Markdown / PDF export.
- **Operational features** — FastAPI backend, SSE progress stream, cancellation, history and snapshot
  queries, SQLite checkpointing, Streamlit frontend, optional API-key auth + per-client rate limiting
  for shared deployments (env-gated, off by default). A feature-flagged resume path can continue a
  failed/cancelled/interrupted run from its checkpoint, from the API and the UI (`RESUME_ENABLED=1`).
- **Reproducible evaluation harness** — fixed 200-case set, deterministic metrics and a documented
  evaluation protocol (see [EVALUATION.md](EVALUATION.md)).

## Example output

A generated report renders as a decision-first document with cited evidence and explicit conditions:

![DeepChoice report preview](docs/report-preview.png)

More examples (and the questions they answer) are in [`examples/`](examples/README.md).

## Architecture

```mermaid
flowchart LR
    C[Client] --> API[FastAPI /research]
    API --> QA[query_analyzer] --> QD[query_adapter] --> MR[multi_retriever]
    MR --> SE[source_evaluator] --> CD[conflict_detector] --> EC[evidence_chain]
    EC --> CS[conclusion_synthesizer] --> RG[report_generator] --> SR[self_reviewer]
    MR --> SRC[(Web / official docs / GitHub / arXiv / community / local KB)]
    SR --> OUT[Markdown / PDF report]
```

```
                ┌───────────────────────────── FastAPI /research ─────────────────────────────┐
 query +        │  query_analyzer → query_adapter → multi_retriever → source_evaluator         │
 candidates ──▶ │      → conflict_detector → evidence_chain → conclusion_synthesizer           │
                │      → report_generator → self_reviewer                                     │
                └──────────────────────────────────────────────────────────────────────────────┘
                                   │                                          │
                         Markdown / PDF report                    SSE progress + history
```

| Node | Responsibility |
|---|---|
| `query_analyzer` | Parse the question, scene and candidates into a research task |
| `query_adapter` | Expand into sub-questions and retrieval queries |
| `multi_retriever` | Web / official docs / GitHub / arXiv / community / local KB |
| `source_evaluator` | Score sources and filter low-quality evidence |
| `conflict_detector` | Detect and arbitrate conflicting evidence |
| `evidence_chain` | Assemble claims with sources; mark unsupported claims |
| `conclusion_synthesizer` | Conditional recommendation, trade-offs, decision branches |
| `report_generator` | Render the chosen report format |
| `self_reviewer` | Check grounding, attribution, contradictions before delivery |

## Quick start

Requires **Python 3.11 / 3.12** and API credentials for an LLM endpoint and Tavily (the repo never stores keys).

```bash
git clone https://github.com/taide05/deepchoice-agent.git
cd deepchoice-agent
python -m venv .venv
# Windows: .venv\Scripts\activate      Linux/macOS: source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env        # fill in your keys
```

Run the backend and the optional frontend:

```bash
# backend (default http://127.0.0.1:8000)
uvicorn deepchoice.server.app:app --host 127.0.0.1 --port 8000

# frontend (new terminal, Linux/macOS syntax; on Windows set $env:API_BASE first)
API_BASE=http://127.0.0.1:8000 streamlit run frontend/app.py
```

Start a research task:

```bash
curl -X POST http://127.0.0.1:8000/research \
  -H "Content-Type: application/json" \
  -d '{
    "query": "We are choosing between Svelte and Vue for a new product. Compare them and tell us when to pick which.",
    "scene_context": "3-person team, no dedicated ops, fast launch matters.",
    "candidate_techs": ["Svelte", "Vue"],
    "constraints": ["3-person team", "fast launch", "limited budget"],
    "report_format": "what_why_how",
    "language": "en"
  }'
```

The response contains a `task_id`; poll `/research/{task_id}/status`, stream events from
`/research/{task_id}/stream`, and fetch the final report from `/research/{task_id}/report`.

### Key API endpoints

| Endpoint | Purpose |
|---|---|
| `POST /research` | Start a research task |
| `GET /research/{task_id}/status` | Task status |
| `GET /research/{task_id}/stream` | SSE progress stream |
| `GET /research/{task_id}/report` | Final report (Markdown) |
| `GET /research/{task_id}/export?format=md\|pdf` | Export report |
| `GET /research/{task_id}/history`, `/snapshot` | History / snapshot (`?attempt=N` inspects one partial attempt) |
| `POST /research/{task_id}/cancel` | Cancel a running task |
| `POST /research/{task_id}/resume` | Continue a failed/cancelled/interrupted task from its checkpoint (feature flag, off by default) |
| `POST /clarify/start`, `/clarify/{sid}/message`, `/clarify/{sid}/finalize` | Optional pre-research clarification |
| `GET /health` | Health check |

## Configuration

All configuration is via environment variables (or a local `.env`, which is git-ignored).
See [`.env.example`](.env.example) for a template.

| Variable | Required | Description |
|---|---|---|
| `DS_FLASH_API_KEY` | yes | LLM endpoint key; aliases `FLASH_API_KEY` / `DEEPSEEK_API_KEY` accepted |
| `DS_FLASH_MODEL` / `DS_FLASH_BASE_URL` | no | Default `deepseek-v4-flash` / `https://api.deepseek.com/v1` |
| `TAVILY_API_KEYS` / `TAVILY_API_KEY` | yes | Web search / extraction; multiple keys comma-separated |
| `GITHUB_TOKEN` / `STACKEXCHANGE_API_KEY` | no | Higher rate limits for those sources |
| `LLM_DS_CONCURRENCY` | no | LLM concurrency limit (default 80) |
| `EVIDENCE_INPUT_BUDGET_CHARS` | no | Evidence budget per case (default 32,000) |
| `REVIEW_V2_AGENTS` | no | B3 add-on review agents (default `0`, off): two focused review agents run after self-review; findings pass a deterministic **rule** gate (non-empty `evidence_ref`, confidence ≥ medium, at most 3 findings, `citation_mismatch` advisory only) and land in `review_findings`; no evidence-anchor check or second judge yet (~30k extra tokens/run) |
| `API_BASE` | frontend | Backend URL used by the Streamlit UI |
| `CHROMA_PATH` | no | Local knowledge-base path |
| `PRECODEX_LLM_MAX` / `PRECODEX_TAVILY_MAX` / `PRECODEX_WALL_MAX_S` | no | Local run stop lines (default 40 / 24 / 900) |
| `LEARNED_DOCS_READONLY` / `RETRIEVAL_CACHE_ENABLED` | no | Freeze knowledge-base writes / retrieval cache for evaluation runs |
| `RESUME_ENABLED` | no | Enable checkpoint resume: the `/resume` endpoint and startup recovery of interrupted tasks (default `0`, off) |
| `RESUME_MAX_ATTEMPTS` | no | Per-task attempt cap when resume is enabled (default 2) |
| `DEEPCHOICE_ENV_FILE` | no | Load one dotenv file from outside the checkout instead of relying on per-checkout `.env` discovery (useful with multiple git worktrees) |
| `DEEPCHOICE_OUTPUT_DIR` | no | Directory for run outputs and `checkpoints.db`, shared across worktrees (default `./outputs`) |
| `DEEPCHOICE_API_KEY` | no | When set, require `X-API-Key` on all non-public endpoints (off by default) |
| `DEEPCHOICE_RATE_LIMIT_PER_MINUTE` | no | Limit mutating requests per client per minute (0 = disabled) |
| `DEEPCHOICE_MAX_ACTIVE_RESEARCH` | no | Admission control: max concurrent research runs (0 = disabled, starts every request immediately) |
| `DEEPCHOICE_MAX_QUEUED` | no | Max queued research runs while all slots are busy (0 = no queue) |
| `DEEPCHOICE_MAX_ACTIVE_PER_CLIENT` | no | Max running research runs per client (default 1) |
| `DEEPCHOICE_MAX_PENDING_PER_CLIENT` | no | Max running+queued research runs per client (default 2) |
| `DEEPCHOICE_QUEUE_TIMEOUT_S` | no | How long a queued run may wait before failing with `queue_timeout` (default 600) |
| `DEEPCHOICE_EVENT_BUFFER_MAX` | no | Max buffered SSE events per task; older progress events are trimmed, done/error are kept (default 1000) |

If the repository has several git worktrees, keep secrets and data outside the checkouts:
set `DEEPCHOICE_ENV_FILE` to one dotenv file (for example `D:\deepchoice-data\.env`) and
`DEEPCHOICE_OUTPUT_DIR` to one shared data directory (for example `D:\deepchoice-data\outputs`).
`HF_HOME` can similarly point at a shared model cache.

### Admission control (feature-flagged)

Admission is **off by default** (`DEEPCHOICE_MAX_ACTIVE_RESEARCH=0`), which keeps the historical
single-instance behaviour: every `POST /research` starts immediately. Setting a positive global cap
bounds the running work and queues the overflow instead of starting every pipeline at once:

- empty slot → `200 {"status": "started"}` (unchanged behaviour);
- queue room → `200 {"status": "queued", "queue_position": N}`; `/status` reports `status="queued"`,
  `queue_position`, `queue_wait_s`, `queue_timeout_s`, and `/stream` emits a `queued` event and waits
  instead of ending early;
- global queue full → `503 {"detail": "queue_full"}` with `Retry-After`;
- per-client running limit → `429 {"detail": "client_concurrency"}` with `Retry-After`;
- per-client running+queued limit → `429 {"detail": "client_pending"}` with `Retry-After`;
- service shutting down → `503 {"detail": "draining"}`; queued runs get a visible terminal failure.

Queued runs do not open a SQLite checkpointer or create an orchestrator until they are actually
dispatched. A queued run that waits longer than `DEEPCHOICE_QUEUE_TIMEOUT_S` fails with
`queue_timeout` and `retryable=true`; cancelling a queued run removes it without consuming a slot.
Progress-stream buffers are bounded by `DEEPCHOICE_EVENT_BUFFER_MAX` (terminal events are never
dropped; a late subscriber of a truncated history gets a `history_truncated` event).

The scheduler-load check (fake runner, **no** LLM/search calls — scheduling only, not model latency):

```bash
python scripts/load_admission.py --json-out load-admission.json
```

### Checkpoint resume (feature-flagged)

Resume is off by default (`RESUME_ENABLED=0`). When enabled, a run that failed, was cancelled, or was
interrupted by a process stop keeps its checkpoint position and can be continued instead of restarted:

- `POST /research/{task_id}/resume` with `{"confirm": true}` continues from the last checkpoint; refusals
  explain themselves (feature disabled, already complete, attempt limit, incompatible graph version, or no
  pending checkpoint).
- `GET /research/{task_id}/status` reports `resumable`, `reason`, `next_node`, `checkpoint_step`, `attempt`
  and `max_attempts`; the UI only shows the resume action when `resumable` is true.
- Attempts are capped by `RESUME_MAX_ATTEMPTS` (default 2). Partial results are kept per attempt
  (`research_snapshot_failed_attempt{N}.json`); `GET /research/{task_id}/snapshot?attempt=N` inspects one.
- With `RESUME_ENABLED=1` the server also recovers interrupted tasks at startup: dead `running` records
  past their own wall-clock limit are turned into inspectable/resumable `interrupted` tasks (completed
  tasks are skipped). `RESUME_RECOVERY_GRACE_S` (default 30) widens the staleness margin.
- Before enabling it on an existing deployment, review the read-only audit:
  `python scripts/resume_audit.py` (resumable count, refusal reasons, startup-recovery candidates).

## Evaluation

A fixed 200-case evaluation set is included in [`benchmarks/cases_formal_200.json`](benchmarks/cases_formal_200.json)
(200 Chinese-language cases across 12 categories — Frontend, Backend, Database, Infra, AI/ML, CI/CD,
Messaging, Observability, Security, Data, Python, Containers — with 50 cases each for solo/team/enterprise/migration).

| Metric | Result |
|---|---|
| Completed | **200 / 200** |
| Usable† | **199 / 200** |
| Decision-grade‡ | **179 / 200** |
| Critical errors (C4) | **1 / 200** |

† A report is *usable* when it answers the question and contains no critical (decision-misleading) error.
‡ A report is *decision-grade* when it is usable and its key claims are evidence-comparable and conditions
are stated. Full protocol, definitions and limitations: [EVALUATION.md](EVALUATION.md).

> Run: 2026-11-05/06; review finalized 2026-11-07. The final batch is 161 baseline reports + 39 repair
> reruns, not a single-commit full rerun.

Raw deterministic metrics: [`benchmarks/results/formal_200_metrics.json`](benchmarks/results/formal_200_metrics.json).

> The numbers above are an **internal evaluation** (fixed set, fixed review protocol, AI-assisted calibrated
> content review). They are not a third-party audit or a human-signed acceptance record, and results should
> not be extrapolated beyond the fixed set. See [EVALUATION.md](EVALUATION.md) for methodology and residual risks.

## Known limitations

- Single-instance, trusted-network deployment by default: no authentication/task ownership unless
  `DEEPCHOICE_API_KEY` is set; for a shared demo enable the optional API key + rate limit and put the
  service behind TLS/reverse proxy.
- Citation `verified` means the page was reachable and passed lexical/citation checks — it does not validate
  model inferences or prove a deployment works.
- Official-doc fetching is bounded (page attempts, HTTP requests, response size, wall-clock deadline); sites
  that render content with JavaScript may only yield navigation pages. Such gaps stay visible in the retrieval
  record and the report.
- Evaluation quality depends on the review protocol; reported numbers are internal and fixed-set only.

## Repository layout

```
src/deepchoice/
├── agents/       # LangGraph nodes (analysis, retrieval, evaluation, synthesis, report, self-review)
├── retrievers/   # web / official docs / GitHub / arXiv / community / local KB
├── clarify/      # optional pre-research clarification
├── formats/      # report formats, citations, PDF export
├── server/       # FastAPI app + SSE
├── utils/        # LLM client, embeddings, evidence helpers
└── state.py      # ResearchState
frontend/         # Streamlit UI
benchmarks/       # evaluation cases and batch tooling
scripts/          # pair diagnostics / case sealing helpers
tests/            # test suite (pytest)
.github/          # CI workflows
```

## Development

```bash
pip install -e ".[dev]"
pytest -q                       # normal Windows shell: 1090 collected / 1089 passed / 1 skipped
                                # DSH sandbox (scratch b0_tmpfix shim): 1086 passed / 4 skipped
                                #   (3 process-guard tests skip in sandboxed shells; they run on a normal Windows shell)
pyflakes src/ tests/            # static check (CI)
vulture src/                    # dead-code check (CI)
```

CI runs on Ubuntu and Windows (Python 3.12): `pytest -q` on both, plus `pyflakes`/`vulture` on Ubuntu.
The preserved-run regression fixtures are shipped in `tests/fixtures/` (sanitized), so the full suite runs in CI.

## B increment (offline evidence, 2026-11)

Three workstreams: B1/B3 are feature-flagged and off by default; B2 records the 32,000-char default decision (the code fallback was aligned from 24,000 to 32,000):

- **B1 · bounded admission and backpressure** — global/per-client limits, FIFO queue, bounded SSE event
  buffer with truncation notice; feature-flagged and **off by default**.
- **B2 · evidence budget** — coverage analysis of the 12k/24k/32k/48k evidence budgets; default stays at
  **32,000 chars** (`EVIDENCE_INPUT_BUDGET_CHARS`).
- **B3 · offline multi-agent review pilot** — two focused review agents evaluated as an offline pilot;
  `REVIEW_V2_AGENTS` stays **off by default**, not production. Decision: v1 self-review remains the
  production review path and the pilot is frozen (no B3.5).

One-page summary: [docs/increment/B-increment-summary.md](docs/increment/B-increment-summary.md);
B3 freeze decision: [docs/increment/B3-product-decision.md](docs/increment/B3-product-decision.md).

## License

MIT — see [LICENSE](LICENSE).
