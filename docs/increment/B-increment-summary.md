# DeepChoice B 增量 · 公开摘要（B0–B3，2026-11-27）

> 分支：`main`；状态：**B0–B3 完成**（发布状态以 `git log --oneline origin/main..main` 为准）。
> 普通 Windows 全量测试：**1090 collected / 1089 passed / 1 skipped**（唯一 skip 是
> `tests/test_frontend_obs.py` 的 streamlit 导入缺陷；DSH 沙箱为 1086 passed / 4 skipped）。
> 本页是公开的一页摘要，数字均来自已入库报告与证据；完整口径、限制与复现命令见链接文档。

## B1 · 有界准入与背压（默认关闭）

- 能力：全局同时运行上限、FIFO 等待队列（实时队列位置）、排队超时；每客户端运行上限与
  running+queued（pending）上限；明确 HTTP 语义（200 started/queued、429 client_concurrency/
  client_pending、503 queue_full/draining，后四者带 `Retry-After`）；SSE 事件缓冲有界 +
  `history_truncated` 显式通知。`DEEPCHOICE_MAX_ACTIVE_RESEARCH=0`（默认）时行为与 B1 前一致。
- 调度测试（假 runner，**不是模型延迟**）：60 请求 / 30 客户端×2 → accepted 10
  （2 started + 8 queued），rejected 50（48 `queue_full` + 2 `client_concurrency`）；
  队列等待 p50 **1.557s** / p95 **2.057s**；所有 accepted 有终态；active 峰值 2（cap 2）、
  queued 峰值 8（cap 8）。
- 真实服务验证：第一轮 **10/12** PASS + 续跑 **3/3** PASS（第一轮只有报告文字，没有独立 JSON；
  续跑证据 `b1-live-validation-postcheck.json`）。
- 边界：默认关闭；单进程内存态（非分布式调度器）；负载数字不是模型延迟；live 验证单 worker，
  优雅停机 draining 未在 live 测。

## B2 · 证据预算与 32k 默认决策

- 12 例 pilot × 12k/24k/32k/48k：可见比 **0.307 / 0.709 / 0.902 / 0.977**；32k 完全包含 **7/12**、
  48k 完全包含 11/12。覆盖按设计随预算单调上升，但 token 成本不单调（每例均值：24k 档 69.7k >
  32k 档 65.3k < 48k 档 67.6k）。
- 24 例 disjoint 确认集 @32k：覆盖均值 **0.849**、**7/24** 完全包含、**17/24** 仍截断 →
  32k 不降档，但也不是全覆盖。两次独立评审一致率 calibrated **54.2%** / C4 **70.8%** /
  unsupported **45.8%**，量化了评审层自身噪声。
- 结论：默认保持 **32,000**（`EVIDENCE_INPUT_BUDGET_CHARS`）；coverage 是确定性主指标；
  未声称稳定的质量提升（成本/质量不做断言）。
- 默认值变化：代码 fallback 由 **24,000** 对齐到 **32,000**（B0 D1）；这是本轮唯一的默认值变化。

## B3 · 离线多 Agent 审查 pilot（v2 默认关闭，非生产）

- 规模：48 份构造集（36 seeded + 12 clean；24 dev / 24 holdout）。v2 为两个聚焦 Agent
  （evidence/gap grounding + decision consistency），只产出 findings，不改写正文；v1 self-review
  仍是生产审查路径。
- 关键词证据：v2 `matched_finding`（primary 关键词在 finding claim）dev/holdout 均
  **16/18 = 88.9%**，primary anywhere **17/18 = 94.4%**，宽松 detected 18/18；
  对照 v1 correction：dev **10/18**、holdout **7/18**。
- precision：30 条等量分层抽样（每组 10 条）24 valid / 5 invalid / 1 uncertain =
  **24/29 ≈ 0.828**（样本均值，**不是**按 findings 分布加权的总体 precision）；
  按当前 pool 加权的派生估计 **≈0.78**（派生值，未重跑 judge）。
- 产品姿态：v2 由 `REVIEW_V2_AGENTS` 控制、**默认 0（关闭）**；仅确定性规则 gate
  （非空 `evidence_ref`、置信度 ≥ medium、最多 3 条、`citation_mismatch` 仅 advisory），
  **没有**证据锚点校验、没有第二道 judge。
- **明确不宣称**：没有重跑 200 例；没有生产级多 Agent 审查；48 份是构造集、每条记录单次运行、
  precision 是 AI 单 judge 抽样、关键词匹配存在 recall 上限（部分类的 primary 在原报告已出现）。
  B3 已冻结为离线 pilot，决策见 [B3-product-decision.md](B3-product-decision.md)。

## 参考

- [B1-admission-report.md](B1-admission-report.md) — 准入/背压实现、契约、负载与 live 验证。
- [B2-evidence-budget-report.md](B2-evidence-budget-report.md)、[B2-confirmation-report.md](B2-confirmation-report.md)
  — 预算实验、32k 决策、24 例确认集与重复评审。
- [B3-review-report.md](B3-review-report.md) — 48 份 pilot 的 detection/correction/precision 与限制。
- [REVIEW-HANDOFF.md](REVIEW-HANDOFF.md) — 范围、已知偏差、复现命令与成本台账。
- [b0_feasibility.json](scratch/b0_feasibility.json) — B0 基线/可行性检查数据（B0 报告见
  [B0-baseline-2026-11-24.md](B0-baseline-2026-11-24.md)）。
