# DeepChoice B2 · 证据预算 v2 与离线重放（2026-11-24）

> 分支：`feat/dc-b2-evidence-budget`（从 `main` 的 B1 合并点 `54fe794` 起）。
> 状态：**B2 完成（代码 + coverage v2 + 离线重放 harness + 12×4 全量实验 + 3 次重复运行 + 48 份
> AI 辅助评审 + 24 例 disjoint 确认集 ×2 评审）。B2 确认集结论见
> [B2-confirmation-report.md](B2-confirmation-report.md)。**
> 实际总消耗 3,140,459（全量）+ 734,243（重复）+ 653,045（评审）+ 2,424,839（确认集与两次评审）tokens。
> 结论：默认预算保持 32,000；覆盖指标为主指标；成本/质量不做断言；评审层自身噪声已量化
> （重复评审一致率 calibrated 54.2%）。B2 遗留确认项已完成。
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

## 4.5 全量 12 例 × 4 档结果（2026-11-24 执行完成）

用户批准后在并发 3、硬上限 3,500,000 tokens 下跑完 **48/48 case-run，实际消耗 3,140,459 tokens**
（平均 65,426/run；未触发 token cap）。原始结果 `docs/increment/scratch/b2-evidence-budget-full.json`
（1.8MB，含 48 份完整报告，未入库）；摘要 `b2-evidence-budget-full-summary.json`（159KB，已入库）。

### 4.5.1 分档聚合（12 例/档）

| budget | tokens 合计 | tokens 均值 | 可见比均值 | 截断来源均值 | decision hits 均值 | 报告字符均值 | 引用数均值 | decision_status 分布 | confidence 分布 |
|---:|---:|---:|---:|---:|---:|---:|---:|---|---|
| 12,000 | 708,828 | 59,069 | 0.307 | 11.8 | 44.2 | 23,082.5 | 60.8 | conditional 11 / insufficient 1 | low 9 / medium 3 |
| 24,000 | 836,672 | 69,723 | 0.709 | 3.6 | 77.1 | 24,013.2 | 64.5 | conditional 11 / insufficient 1 | low 8 / medium 4 |
| **32,000（baseline）** | **783,364** | **65,280** | **0.902** | **1.5** | **80.1** | **20,917.0** | **47.2** | conditional 10 / insufficient 1 / recommended 1 | low 6 / medium 6 |
| 48,000 | 811,595 | 67,633 | 0.977 | 0.5 | 80.5 | 21,551.3 | 54.8 | conditional 11 / recommended 1 | low 6 / medium 6 |

### 4.5.2 逐 case 决策状态（paired）

```text
F200-001: 12k conditional | 24k insufficient | 32k insufficient | 48k conditional
F200-021: 12k insufficient | 24k conditional | 32k conditional | 48k conditional
F200-049/073/101/117/125/157/165/193: 四档均 conditional
F200-137: 12k/24k/32k conditional | 48k recommended（winner=Weights & Biases）
F200-177: 12k/24k/48k conditional | 32k recommended（winner=uv）
```

### 4.5.3 解释（必须带限制读）

1. **覆盖指标按设计随预算单调上升**：可见比 0.307→0.709→0.902→0.977，截断来源 11.8→3.6→1.5→0.5，
   decision hits 44→77→80→80。这是确定性的证据包行为，可作为 B2 的主指标。
2. **token 成本没有随预算单调下降**：12k 均值 59,069 比 32k（65,280）低约 9.5%，但 24k 均值反而
   高于 32k（回答长度/自审输出方差远大于 prompt 证据差），48k 与 32k 基本持平（+3.6%）。
   在单次运行、无重复的 pilot 里，**不能用总 token 断言“降预算省钱”**；需要按 agent 拆分
   prompt/completion 或多次重复才能得到稳定成本曲线。
3. **决策级结构化代理没有显示出稳定的“预算越大越好”**：四档的 decision_status 都以 conditional
   为主（各档 10–11/12），仅个别 case 在两档间翻转（F200-001、F200-021、F200-137、F200-177），
   且翻转方向并不单调。单次运行下无法区分“证据内容变化导致的决策变化”与“模型输出随机性”；
   不能据此宣称 12k/24k 损失或 48k 提升质量。
4. 引用数/报告长度同样有较大波动（47–65 引用、20.9k–24.0k 字符），未显示预算趋势。
5. F200-101 在 48k 仍只有 0.73 可见比（长文 case），说明 48k 也不是“完全覆盖”档。

**结论（pilot 级）**：32k baseline 在覆盖上明显优于 24k/12k（0.902 vs 0.709/0.307），而 48k 只对
少量长文 case 有额外覆盖收益；**没有证据支持把默认从 32k 降低**；也没有证据支持把默认升到 48k。
质量层结论必须等下一步的评审化指标与重复运行，当前不下“预算 A 优于 B”的质量断言。

## 4.6 重复运行：分离模型/服务端随机性（2026-11-24）

单次分档比较的主要威胁是同一证据在不同次运行也可能给出不同 decision_status。用相同代码与存档，
对两个关键 case × 两档（12k/32k）× 3 次重复共 **12 次 run，实际 734,243 tokens**：

```powershell
python scripts/eval_evidence_budget.py --live --cases F200-001,F200-101 \
  --budgets 12000,32000 --repeats 3 --concurrency 3 --token-cap 1200000 \
  --output docs\increment\scratch\b2-repeat-cells.json
```

| case | budget | 3 次 decision_status | tokens min/mean/max | 可见比 |
|---|---:|---|---:|---:|
| F200-001 | 12,000 | conditional, conditional, **insufficient_evidence** | 44,644 / 48,874 / 54,325 | 0.41 |
| F200-001 | 32,000 | conditional, conditional, **insufficient_evidence** | 51,925 / 66,634 / **89,168** | 1.00 |
| F200-101 | 12,000 | conditional ×3 | 49,578 / 56,357 / 60,367 | 0.16 |
| F200-101 | 32,000 | conditional ×3 | 62,920 / 72,883 / 80,512 | 0.54 |

- **4 个 cell 中 2 个出现同 cell 状态翻转**（F200-001 在两档都出现），说明即使
  `temperature=0`，服务端/解码也非确定；单次运行里 12k 与 32k 的决策差异**不能**归因于预算。
- 同 cell token 波动可达 **1.72×**（51,925→89,168）；上一节的“每档 token 均值”因此只是描述量，
  不能用于成本结论。证据覆盖（visible_ratio/omitted_sources）在同 cell 内完全一致，是确定性量。
- 结论：质量/成本比较至少需要 **每 cell ≥3 次重复**或按 agent 拆分 prompt/completion token；
  默认仍保持 32k（覆盖更稳），不基于本次重复做降档/升档决定。

## 4.7 AI 辅助评审：48 份报告的 rubric 打分（2026-11-24）

对 48 份全量报告做了一次 AI 辅助评审（deepseek-flash，temperature 0，JSON 输出；只看报告+任务+
存档引用标题，不看完整正文），并做确定性结构检查与引用解析：

```powershell
python scripts/review_budget_reports.py --live --concurrency 4 --token-cap 600000 \
  --input docs/increment/scratch/b2-evidence-budget-full.json \
  --output docs\increment\scratch\b2-report-review.json
```

**48/48 份完成评审，评审调用消耗 653,045 tokens**（cap 在调用前检查，最后一批在飞行的调用使实际值
略高于 600k 软上限；记录实际值）。

| budget | 评审份数 | answers | conditions | evidence_calibrated | C4 错误率 | unsupported 均值 | 结构 A/B |
|---:|---:|---:|---:|---:|---:|---:|---|
| 12,000 | 12 | 1.00 | 1.00 | 0.75 | 0.25 | 0.67 | A 12 |
| 24,000 | 12 | 1.00 | 1.00 | 0.75 | 0.167 | 0.50 | A 11 / B 1 |
| **32,000** | 12 | 1.00 | 1.00 | 0.75 | **0.417** | 0.83 | A 11 / B 1 |
| 48,000 | 12 | 1.00 | 1.00 | 0.667 | 0.25 | 0.67 | A 11 / B 1 |

- 四个档在 answers/conditions 上全为 1.0（结构化检查全部 A/B，判别力不足）；
  evidence_calibrated、C4 错误率、unsupported claim 数**没有随预算单调改善**。
- 32k 的 C4 错误率在本轮最高（5/12），但这是 **n=12、单评审、单次报告** 的结果，不能作为“32k 更差”
  的证据；同样 24k 最低也不能作为“24k 更好”。评审是 AI 辅助，不是人工验收记录。
- 引用解析（修正计数口径后）：48 份报告共 **2,755 个引用标签，匹配 2,711 个（98.4%）**。
  方括号 `[Source: ...]` 形式全部可解析到存档 registry 标题；残余 44 个未匹配几乎全部来自
  裸 `Source: ...` 内联形式（标签与中文叙述粘连导致解析歧义），不是可确认的错引。
  另有 **2/48 份报告完全没有引用标签**（F200-021 32k、F200-117 48k，二者 decision_status 仍是
  conditional），属于报告渲染/模型输出不一致的观察，需在 B3 前决定是否接受。
- 结论：本评审不支持“48k 更好”或“12k/24k 更差”的质量断言；它只提供 B2 的**描述性**质量画像，
  并确认引用标签基本可解析（方括号形式 100%）。

## 4.8 B2 补充后的结论

1. **默认 32,000 保持不变**（B0 裁决维持）：32k 覆盖 0.902 且 7/12 完全包含，12k/24k 覆盖明显更低；
   48k 仅对少量长文 case 有额外覆盖收益，不足以支撑全局升档。
2. **覆盖指标是 B2 的可靠主指标**（确定性）：`visible_ratio`、`omitted_sources`、
   `fully_included_sources`、`decision_window_hits` 在重复运行中不变，可直接用于报告与后续 B3。
3. **成本结论不成立**：单次总 token 波动（同 cell 达 1.72×）远大于 prompt 证据差；如后续要做降本，
   必须按 agent 拆分 token 并每 cell 重复 ≥3 次。
4. **质量结论不成立**：AI 辅助评审没有稳定档位差异；C4 需要多次评审/多人复核；本次不作质量断言。
5. **确认集已完成（B3 之后补做）**：24 个 disjoint case @ 32k + 两次独立评审，见
   [B2-confirmation-report.md](B2-confirmation-report.md)。要点：32k 在确认集上覆盖均值 0.849、
   7/24 完全包含（17/24 仍截断）→ 不降档、也不是全覆盖；两次评审一致率 calibrated 54.2% / C4 70.8%
   → 证明 B2 的单次评审差异处于评审噪声内，“不作质量断言”的结论得到直接证据支持。


## 5. 已知限制（对外表述必须带）

- 证据来自存档 `stored body`：B0 统计 22.3% 的 body source 有 stored 截断（官方页默认 8,000 chars），
  重放只能比较“模型实际看到的已存正文”，不能宣称整页原文覆盖。
- 存档快照是 2026-11-05/06 旧代码产物；本轮重放使用当前 synthesis/self-review 代码。**同一 tier 之间
  的 paired 对比有效**（同一证据、同一代码），但绝对质量不能直接与历史 200 例数字比较。
- 无检索方差；这既降低了噪声，也意味着结论不外推到“live 检索质量”。
- 12 例 pilot 不是独立样本、不做显著性声明；完成后需要 24–30 个 disjoint 同池 case 的确认集才能谈泛化。
- 脚本只记录结构化信号（decision_status/confidence/report 长度/coverage/token），不替代人工/AI 评审；
  C4 只作 guardrail，不作为主指标。
- **同 cell 非确定性**：重复运行显示同一 case+budget 的 decision_status 可翻转、总 token 可差 1.72×；
  因此本报告所有跨档质量/成本差异都是描述性的，不作因果或显著性结论。
- **评审是 AI 辅助**（单评审、n=12/档），不是人工验收；引用统计中裸 `Source:` 形式存在解析歧义，
  且发现 2/48 份报告零引用标签——这是渲染/输出一致性观察，不是预算效应。

## 6. 下一步

1. **B2 全量实验已完成**（第 3/4/4.5/4.6/4.7 节）：覆盖、重复运行、AI 辅助评审三类证据已齐；
   质量层结论保持“无显著差异”，默认 32k 不变。
2. **B3 启动**（用户决定优先进入 B3）：全离线 pilot；B2 的 coverage 字段与引用解析器可直接复用。
   B2 确认集已完成：24 个 disjoint case @32k + 两次独立评审（calibrated 54.2% / C4 70.8% /
   unsupported 45.8%），见 `docs/increment/B2-confirmation-report.md`；不再放在 B3 之后补。
3. B2 可直接复用的资产：`scripts/eval_evidence_budget.py`（--repeats/--concurrency）、
   `scripts/review_budget_reports.py`（结构检查 + AI rubric）、`shared_evidence_package` 覆盖字段、
   引用标签解析（方括号 + 裸 Source 两种形式）。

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
