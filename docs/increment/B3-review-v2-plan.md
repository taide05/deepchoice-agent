# DeepChoice B3 · 审查层 v2 与离线 pilot（执行计划，2026-11-24）

> 分支：`feat/dc-b3-review-v2`（从 `main` 的 B2 合并点 `09ca05e` 起；main 已本地合并 B1+B2）。
> 状态：**S1–S5 完成；v2 已以 feature flag 接入（默认关闭）。** 本文件固定执行口径与阶段，
> 并记录 S1–S5 的结果与修订；最终结果见 `docs/increment/B3-review-report.md`。
> 约束不变：不 push；不重跑 200 例；不改简历/TEE/200 例题集；证据只用“模型实际看到的存档正文”。

## 1. 目标

1. 建一个**可复现的审查评测集**：36 个 seeded error（6 类 × 6）+ 12 clean，共 48 份报告，
   24 dev / 24 holdout，按 category/scene 分层（来自 B0 第 6 节裁决，全部由存档报告构造）。
2. 先做 **v1 gap audit**：用当前 `self_reviewer` 跑 24 份 dev，量化
   detection / correction / false-positive，找出 v1 的真实缺口。
3. 按缺口实现 **v2 审查层**（两个 Agent；具体分工在 S3 前基于 v1 结果定稿），再在 holdout 上评测。
4. 产出 B3 报告：分类型检测率、纠正率、clean false-positive、成本/调用次数、限制。

## 2. 评测集（计划固定）

| 项 | 口径 |
|---|---|
| 规模 | 36 seeded + 12 clean = 48；24 dev / 24 holdout |
| 分层 | 12 category × 4 scene 中按可用报告抽样；dev/holdout 近似等分 |
| 来源 | 200/200 存档最新快照的报告 + final_recommendation + evidence_chains + constraints |
| 证据校验边界 | 只对 stored body（B0：22.3% body source 有 stored 截断，官方页 8k cap）校验；不宣称整页原文 |

### 2.1 六类 seeded error（每类 6 个）

| # | 错误类 | 注入方式（报告文本/结构化字段） | 数据池（B0 统计） |
|---:|---|---|---|
| 1 | 无来源支持（unsupported claim） | 在 decisive claim 后插入一个正文中不存在的事实/阈值 | 200/200 有正文 |
| 2 | 引用不匹配（citation mismatch） | 把 `[Source: ...]` 指向另一来源，或引用与正文相矛盾 | 189/200 有 citation registry |
| 3 | 违反约束 / 编造阈值 | 插入与 task constraints 冲突的建议或编造硬阈值 | 200/200 有 constraints |
| 4 | 检索缺口写成产品缺陷 | 把 empty_sources/partial_failures 的缺口写成产品事实或结论 | 200/200 有缺口记录 |
| 5 | 反转比较方向 | 改写 trade_off/winner 为相反方向 | 200/200 有 ≥3 trade_offs |
| 6 | 结论与冲突矛盾 | 把已记录的冲突解决结果写成与冲突记录相反 | 128/200 有 conflicts |

（B0 表中“候选第 7 类：结论与冲突矛盾”即第 6 类；若 S1 发现某类注入池不足，再按 D3 用
12–18 份 live 报告作 fallback，并单独记成本。）

### 2.2 clean 样本

12 份未注入、但属于“有真实缺口/低置信”的存档报告（不是完美报告）：clean 的 false-positive
要看审查层是否把真实低置信误报成错误。gold label = 无 seeded error。

## 3. 指标

- **Detection**：seeded error 是否被 reviewer 的 checks/corrections/knowledge_gaps 命中；
  分类型计数（per-class detection rate）、是否定位到正确位置/来源。
- **Correction**：reviewer 是否修正该错误且未引入新错误（对结构化字段与报告文本分别判定）。
- **False positive**：clean 报告中报出的“错误”数量（按修正动作计数）。
- **Evidence validation**：引用/正文核对是否只依据 stored body；错误地引用截断外内容记 false claim。
- **Cost**：reviewer 调用次数（上限 144）、tokens；v1/v2 分开统计。
- 判定方式：确定性规则（可机器判定）+ 必要的 AI/人工复核（记录口径，不称人工验收）。

## 4. 阶段与预算

| 阶段 | 内容 | 成本量级 |
|---|---|---:|
| S1 | 数据集构建（注入器 + gold label + 分层） | 0 token |
| S2 | v1 gap audit：24 dev × 1 次 self-review | ≈58 万 tokens（B0 口径，单次 24k 量级） |
| S3 | v2 两个 Agent 实现 + 24 dev 复测 | 待 S2 结果核定；总计 reviewer calls ≤144 |
| S4 | 24 holdout 评测（v1 vs v2） | 含在 144 call 预算内 |
| S5 | B3 报告 + 限制 | 0 token |

**Stage gate**：S2 完成后先产出 v1 gap 表；v2 的 Agent 分工与预算需基于 gap 表定稿再进入 S3。
全程离线优先；只有证据类样本不足才补 live（D3），补 live 需单独记账。

## 5. 交付物

- `scripts/build_review_eval.py`（S1：48 份评测集 JSON，含注入记录与 gold label）
- `scripts/run_review_eval.py`（S2/S4：跑 reviewer、抽取检测/纠正/false-positive、输出 JSON 摘要）
- v2 审查层代码（S3 定稿后）
- `docs/increment/B3-review-report.md`（S5）
- 证据 JSON 入 `docs/increment/scratch/`；大文件（完整报告副本）按 B0/B2 惯例：摘要入库、
  原始大文件本地保留不入库。

## 6. 已知限制（B3 报告必须带）

- 存档正文有 stored 截断（22.3% body source），证据类错误只能校验“模型实际看到的正文”。
- 48 份 pilot 是构造集：注入错误是人工/规则注入，不等同于真实错误分布；结论不外推到全部 200 例。
- 审查层质量用 detection/correction/false-positive 描述，不做显著性声明；clean 只有 12 份。
- 模型/服务端在 temperature 0 下也非确定（B2 重复运行已证）；v2 若需比较，关键格需重复 ≥2 次。

## 8. S2 进展：v1 gap audit（2026-11-24）

- `scripts/run_review_eval.py` 已实现：从存档重建 state、跑 v1 self-reviewer、LLM observer 捕获原始
  review JSON 与 token usage，按 gold 关键词计 detection/correction/clean FP，输出逐条 + 聚合 JSON。
- dev 24 份结果（24/24 completed，**1,036,232 tokens**，24 calls，均值 43,176/条）：
  detection 11/18 = 61.1%，correction 10/18 = 55.6%。
  - 3/3：unsupported_claim、constraint_violation；
  - reversed_comparison detection 3/3 / correction 2/3；citation_mismatch 2/3；
  - **盲区：retrieval_gap_as_fact 0/3、conflict_contradiction 0/3**。
  - clean 6/6 收到 correction（15 条、0 rejected）→ clean FP 口径需细化。
- 结果与缺口分析见 `docs/increment/B3-review-report.md` 第 2 节；证据
  `docs/increment/scratch/b3-v1-gap-audit-summary.json`（入库）+ 全文（275KB，本地保留）。
- **Stage gate**：S3 两个 Agent 的分工与预算（≈1.65M tokens、calls 120/144）已在报告第 3 节提案，
  待确认后执行；确认前不写 v2 代码、不跑 holdout。

## 9. S3 进展：v2 两 Agent dev 已执行（2026-11-24）

- 已实现 `src/deepchoice/agents/review_v2.py`（A=evidence/gap grounding，B=decision consistency，
  仅产出 findings，不改写正文）+ `scripts/run_review_v2_eval.py`（dev 24 份，A+B 并发）。
- dev 结果：seeded detection **18/18 = 100%**（v1 11/18）；v1 盲区两类均 3/3（gap-as-fact、
  conflict-contradiction）；reversed/unsupported/constraint 也 3/3；citation 任意关键词 3/3
  （claim 口径 1/3，primary 是引用标题、原报告本来就有）。
- 成本 **791,824 tokens**（48 次调用，均值 32,993/份），是提案 dev 估算的 2.5 倍；未被 cap 截断。
- **高召回、低精度**：共 181 findings；seeded 正确 kind 中 27 条与任意 gold 关键词匹配
  （18 条含 primary、17 条 primary 在 claim，每份 ≥1），其余可能真实/误报；
  clean 6/6 共 41 条 findings。S4 需要 precision 复核；v2 暂不能直接替换 v1。
- S4 方案与追加预算（A/B/C 三选一）见 `B3-review-report.md` 第 3.3 节，**待用户确认后跑 holdout**。
- 单测 `tests/test_review_v2.py` 6 passed；全量 1061 passed / 4 skipped。

## 10. S4 / S5 完成：holdout + precision 复核（2026-11-24）

用户选择方案 C 后完成 holdout 24 份的 v1 与 v2 配对评测 + 30 条 findings precision 复核：

- v1 holdout：919,435 tokens，detection 10/18 = 55.6%，correction 7/18 = 38.9%；
  `retrieval_gap_as_fact`/`conflict_contradiction` 仍 0/3，`unsupported_claim` correction 0/3。
- v2 holdout：775,666 tokens，任意关键词 detection 18/18；matched_finding（primary 在 claim）
  **16/18 = 88.9%**（primary anywhere 17/18 = 94.4%；任意关键词 17/18 = 94.4%）：
  gap-as-fact 3/3、conflict 主关键词 3/3、reversed/unsupported/constraint 3/3、citation claim
  1/3（anywhere 2/3、任意关键词 2/3）。分类型相加 1+3+3+3+3+3 = 16/18，与总行一致
  （离线重算修正了旧稿 15/18 与分项 16/18 的矛盾）。
- precision（30 条等量分层抽样，76,636 tokens）：24 valid / 5 invalid / 1 uncertain；
  0.83 是 gold_matched/clean/other_seeded 各 10 条的等权样本均值（24/29 decided），
  不是按 findings 分布加权的总体 precision；按当前 findings pool（36/77/244）加权的派生估计
  ≈0.78（派生值，未重跑 judge）。
- B3 总消耗 **3,599,793 tokens**；reviewer calls **144/144**（S2 24 + S3 48 + S4 v1 24 + S4 v2 48）。
- 结论：v2 作为 v1 补充 detector 有价值，但 precision 等权样本均值 ≈0.83（pool 加权派生 ≈0.78）、
  clean findings 多、citation_mismatch 弱，不能无门槛自动改报告。下一步建议 feature flag 接入 +
  规则 gate（当前已实现：非空 evidence_ref、置信度、最多 3 条、citation_mismatch advisory；
  证据锚点校验/第二道 judge 未实现），再评估全量 200 例；B2 确认集已完成（24 个 disjoint case
  @32k + 两次评审；54.2% / 70.8% / 45.8%），见 `docs/increment/B2-confirmation-report.md`。
  B3 离线 pilot 到此定稿（`B3-review-report.md` S5 完成）。
