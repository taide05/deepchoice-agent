# DeepChoice B3 · 审查层 v2 与离线 pilot（执行计划，2026-11-24）

> 分支：`feat/dc-b3-review-v2`（从 `main` 的 B2 合并点 `09ca05e` 起；main 已本地合并 B1+B2）。
> 状态：**B3 启动（计划先行）**。本文件只固定执行口径与阶段，不含结果；结果写入
> `docs/increment/B3-review-report.md`（后续）。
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

## 7. S1 进展（2026-11-24）

- `scripts/build_review_eval.py` 已实现并跑通：200/200 存档匹配；48 份评测集 **validation 无问题**
  （dev/holdout 各 24：18 seeded + 6 clean；6 类各 6；0 degraded、0 scene fallback；clean 全部未修改）。
- 评测集：`docs/increment/scratch/b3-review-eval-summary.json`（入库，16KB）+
  `b3-review-eval-full.json`（5.5MB，含完整报告与 gold label，本地保留不入库）。
- 单测 `tests/test_build_review_eval.py`：10 passed（plan 48 格、每 split 18+6、每类 6、注入器契约、
  端到端合成数据构建、非法 cell 报错）；全量 1050 passed / 4 skipped。
- 风险记录：注入文本是规则模板（中英双语按 task.language），不是自然错误分布；后续 S2 判定用
  gold `detect_keywords`/`expected_fix`，不依赖注入文本风格。
