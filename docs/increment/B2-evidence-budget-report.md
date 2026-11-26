# DeepChoice B2 · 证据预算 v2 与离线重放（2026-11-24）

> 分支：`feat/dc-b2-evidence-budget`（从 `main` 的 B1 合并点 `54fe794` 起）。
> 状态：**B2 代码与 dry-run 覆盖分析完成；live 4-run smoke 已完成并记录真实成本；48 次全量分档实验待用户批准预算后执行。**
> 本轮未 push；未重跑 200 例；未改简历/TEE/200 例题集。

## 1. 口径与裁决

- **D1（B0 裁决）**：`EVIDENCE_INPUT_BUDGET_CHARS` 代码 fallback 由 24,000 对齐到 **32,000**（commit
  `e237132`）。当前 effective = 32,000，与 README/.env.example 及 2026-11-05/06 的 200 例批次一致。
- **B2 baseline = 32,000**；实验档 **12k / 24k / 32k / 48k**（同值去重后 4 档）。
- **实验集**：正式 200 例中按 category 各取 1 个（确定性排序，12 例，覆盖 12 category；scene 由 case 自带）。
  B0 已证明：200/200 例在存档里有报告+推荐+证据链，body≥3 source 且 ≥3,000 chars。
- **离线重放**：从 `research_snapshot.json` 还原 pre-synthesis 状态，只重跑 synthesis → report →
  self-review，不重新检索。B0 已验证 12/12 抽样在相同 budget 下可逐项复现原证据包
  （stored/visible/full_included/sources 完全一致）。
- 字符预算就是字符：报告不把字符数写成 token 数。
- 评级口径：本阶段只做**离线 paired 对比**（同一存档证据、同一 case、只改预算），不宣称泛化；
  12 个样本不做显著性声明。

## 2. 实现内容

| 文件 | 改动 |
|---|---|
| `src/deepchoice/utils/candidate_identity.py` | 证据包新增聚合：`visible_ratio`、`omitted_sources`、`fully_included_sources`、`decision_window_hits`；每个 view 新增 `selected_chars` 与 `decision_window_hits`（可见范围内保留的决策关键词窗口数，每来源 cap 12，与截取优先级一致） |
| `src/deepchoice/agents/conclusion_synthesizer.py` | `quality_signals[conclusion_synthesizer]` 新增 `evidence_visible_ratio`、`evidence_omitted_sources`、`evidence_fully_included_sources`、`evidence_decision_window_hits` |
| `src/deepchoice/agents/self_reviewer.py` | 同上四个字段（与 synthesis 同源同值；自审与合成读取同一共享证据包） |
| `src/deepchoice/evaluation/simple_baseline.py` | 双臂 harness 的 shared-evidence signal 也带这四个聚合，方便后续评测 |
| `scripts/eval_evidence_budget.py`（新增） | 离线重放脚本：默认 **dry-run**（只算证据包覆盖，不调用模型）；`--live` 才真实调用 LLM；`--token-cap` 硬性成本上限；快照索引缓存；输出每次 run 的 token/耗时/decision_status/coverage 与汇总 JSON |
| `tests/test_evidence_budget_v2.py`（新增，9 tests） | 全覆盖/超预算/零来源的聚合与逐来源不变量；`decision_windows` 开关；synthesis 与 self-review 的 quality_signals 覆盖字段接线与数值一致性；预算不越界（500/2000/100k 参数化） |

关键不变量（单测固化）：超预算时 `omitted_chars == stored_chars - selected_chars`、
`visible_chars >= selected_chars`（序列化省略标记会让可见文本略长于选中区间）、
`visible_ratio == visible_chars / total_stored_chars`、`visible_chars <= budget_chars`。

验证（2026-11-24，DSH 沙箱 + workspace basetemp）：本 B2 定向测试
`tests/test_evidence_budget_v2.py tests/test_shared_evidence_window.py tests/test_evidence_inputs.py
tests/test_self_review_efficiency.py` → **25 passed**；全量 **1037 passed, 4 skipped, 0 failed
in 113.76s**（4 skipped = 3 个沙箱 taskkill 能力 skip + 1 个既有 skip）；`pyflakes` 干净。

## 3. Dry-run：12 例 × 4 档的覆盖分析（0 token）

命令：

```powershell
python scripts/eval_evidence_budget.py --sample-per-category 1 \
  --budgets 12000,24000,32000,48000 --output docs/increment/scratch/b2-evidence-budget-dryrun.json
```

真实输出汇总（2026-11-24，200 例存档，12 例确定性样本，48 个 package）：

| budget | 可见比均值 | 完全包含的 case | 被截断来源均值 | decision_window_hits 均值 |
|---:|---:|---:|---:|---:|
| 12,000 | 0.307 | 0/12 | 11.8 | 44.2 |
| 24,000 | 0.709 | 1/12 | 3.6 | 77.1 |
| **32,000（baseline）** | **0.902** | **7/12** | **1.5** | **80.1** |
| 48,000 | 0.977 | 11/12 | 0.5 | 80.5 |

- **四档都产生真实差异**：12k 下所有 case 都被实质截断（可见比 0.16–0.42）；24k 仍有 11/12 被截断；
  32k baseline 有 5/12 仍被截断（`F200-073`、`F200-101`、`F200-117`、`F200-157`、`F200-177`）；
  48k 解决其中 4 个，只剩 `F200-101` 仍有截断（0.73）。
- **decision_window_hits 随预算上升而增加**（44→80）：预算越紧，决策关键词窗口保留得越少；
  12k 仍保留约一半（anchor 优先级策略在起作用，但不等于事实完整）。
- 结论：32k 作为 baseline 不是“无截断”的档位；48k 只对长文子集（1–5/12）有额外覆盖面，
  与 B0 的 200 例统计（48k 只在约 15% case 上有区别）方向一致。

## 4. Live 4-run smoke（真实成本，已花 250,339 tokens）

命令（真实 LLM，无检索；`--token-cap 400000` 作为硬上限）：

```powershell
pwsh -Command "cd D:\deepchoice-agent; python scripts/eval_evidence_budget.py --live \
  --cases F200-001,F200-101 --budgets 12000,48000 --limit 4 --token-cap 400000 \
  --output docs/increment/scratch/b2-evidence-budget-smoke.json"
```

真实结果（2026-11-24）：

| case | budget | tokens | 耗时 | decision_status | confidence | 报告字符 | 证据可见比（dry-run 同包） |
|---|---:|---:|---:|---|---|---:|---:|
| F200-001 | 12,000 | 50,120 | 118.2s | insufficient_evidence | low | 19,567 | 0.41 |
| F200-001 | 48,000 | 55,710 | 104.3s | conditional | low | 20,128 | 1.00 |
| F200-101 | 12,000 | 52,012 | 138.5s | conditional | low | 20,138 | 0.16 |
| F200-101 | 48,000 | 92,497 | 256.9s | conditional | medium | 23,298 | 0.73 |

- 合计 **250,339 tokens / 4 runs**（平均 62,585 tokens/run；无检索调用）。未出现 402/额度不足。
- 观察（**不作为质量结论**，n=2）：F200-001 在 12k 下退化为 `insufficient_evidence`，48k 恢复
  `conditional`；F200-101 在 48k 下 confidence 从 low 升到 medium、报告更长。这与“32k baseline 仍
  截断长文”的方向一致，但需要 12 例全量分档数据才能判断是否稳定。
- 脚本 bug 与修正：smoke JSON 的每次 run 的 `evidence` 字段为 null（`_live_replay` 在 self-reviewer
  覆盖 `quality_signals` 后才读取 synthesis 信号）。已修正为分别捕获 synthesis/reviewer 的返回信号；
  smoke 表中“证据可见比”取自同 case/同 budget 的 dry-run（证据包构建确定且已验证一致），
  全量实验会直接记录。
- 成本投影（按 smoke 平均 62,585 tokens/run）：**48 次 case-run ≈ 3.0M tokens**（区间约 2.5–3.4M，
  取决于长文 case 与 48k 档占比）；脚本串行耗时约 1.9–3.4 小时。**执行前需用户确认该预算**。

## 5. 已知限制（对外表述必须带）

- 证据来自存档 `stored body`：B0 统计 22.3% 的 body source 有 stored 截断（官方页默认 8,000 chars），
  重放只能比较“模型实际看到的已存正文”，不能宣称整页原文覆盖。
- 存档快照是 2026-11-05/06 旧代码产物；本轮重放使用当前 synthesis/self-review 代码。**同一 tier 之间
  的 paired 对比有效**（同一证据、同一代码），但绝对质量不能直接与历史 200 例数字比较。
- 无检索方差；这既降低了噪声，也意味着结论不外推到“live 检索质量”。
- 12 例 pilot 不是独立样本、不做显著性声明；完成后需要 24–30 个 disjoint 同池 case 的确认集才能谈泛化。
- 脚本只记录结构化信号（decision_status/confidence/report 长度/coverage/token），不替代人工/AI 评审；
  C4 只作 guardrail，不作为主指标。

## 6. 下一步

1. 用户确认 ~3.0M tokens 预算后，跑 12 例 × 4 档（最多 48 次 case-run），产出分档表：
   每例 paired 变化、usable/decision-grade 的结构化代理、unsupported claim 数（需要评审流程）、
   token、P50/P95、`visible_ratio`、`omitted_sources`、`decision_window_hits`。
2. 按计划做同池 24–30 个 disjoint case 的确认集（默认预算不动）。
3. 仍需完成：B1 的真实服务端到端 1 例验证（已获同意，未执行）；B3 先全离线 pilot。

## 7. 复现命令

```powershell
# dry-run（无模型调用）
cd D:\deepchoice-agent
python scripts/eval_evidence_budget.py --sample-per-category 1 \
  --budgets 12000,24000,32000,48000 \
  --output docs\increment\scratch\b2-evidence-budget-dryrun.json

# live 4-run smoke（真实 LLM；token-cap 为硬上限）
pwsh -Command "cd D:\deepchoice-agent; python scripts/eval_evidence_budget.py --live \
  --cases F200-001,F200-101 --budgets 12000,48000 --limit 4 --token-cap 400000 \
  --output docs\increment\scratch\b2-evidence-budget-smoke.json"

# 单元测试
python -m pytest tests/test_evidence_budget_v2.py tests/test_shared_evidence_window.py \
  tests/test_evidence_inputs.py tests/test_self_review_efficiency.py -q
```
