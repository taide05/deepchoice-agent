# B3 产品决策记录（2026-11-27）

> 状态：**已决策并冻结**。本文只记录产品取舍，不改变代码、测试或默认行为。

## 决策

- **B3 v2 冻结为离线 pilot，不启动 B3.5。**
- `REVIEW_V2_AGENTS` 保持默认 **`0`（关闭）**；需要复现实验时由使用者显式开启。
- **v1 self-review 继续作为生产审查路径**（改写/自审主流程不变）。
- 不新增生产化工作（不默认开启 v2、不加观测端点、不做证据锚点校验或第二道 judge）。

## 依据

证据来自 [B3-review-report.md](B3-review-report.md) 的 48 份构造集离线 pilot（24 dev / 24 holdout）：

- v2 `matched_finding`（primary 关键词在 finding claim）dev/holdout 均 **16/18 = 88.9%**，
  primary anywhere **17/18 = 94.4%**；对照 v1 self-review correction dev **10/18**、
  holdout **7/18**。v2 确实补上了 v1 的两个盲区（retrieval_gap_as_fact、conflict_contradiction）。
- precision 只有 30 条 **AI 单 judge** 抽样：24 valid / 5 invalid / 1 uncertain，等量分层样本均值
  **24/29 = 0.828**；按 pool 加权的派生估计 **≈0.78**（派生值，未重跑 judge）。clean 记录 6/6
  仍有 findings，citation_mismatch 最弱。
- 评测为**单次运行**、无重复；构造集不等同自然错误分布；提取类指标受关键词口径限制
  （部分类的 primary 关键词在原报告已出现，matched 是 recall 上限）；生产侧**没有**证据锚点校验、
  **没有**第二道 judge，也**没有** live 配对评测。
- 结论：**当前收益（作为 v1 补充 detector）不足以承担生产化成本**（gate 增强、稳定性验证、
  live 配对评测、观测端点）。因此保留离线 pilot 作为可复核证据，而不是推进 B3.5。

## 重新评估条件（满足任一才启动 B3.5）

1. **目标岗位/用户明确要求生产级多 Agent 审查能力**；
2. **需要自动修正报告**（而不只是提示 findings）；
3. **愿意投入 3–5 天 + 12–24 例 live paired 评测预算**。

届时再补人工/AI adjudication（证据锚点校验/第二道 judge）与 `/review_findings` 类观测端点，
并在 live 配对评测上重新评估生产化；在此之前 v2 保持默认关闭。

## 不改变的部分

- 不改 v1 生产审查路径；不默认开启 v2；不新增代码/测试；不重跑 200 例；不启动 B3.5。

## 参考

- [B3-review-report.md](B3-review-report.md) — pilot 结果、限制与已知偏差。
- [B-increment-summary.md](B-increment-summary.md) — B0–B3 公开一页摘要。
- [REVIEW-HANDOFF.md](REVIEW-HANDOFF.md) — 审阅移交、复现命令与成本台账。
