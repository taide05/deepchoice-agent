# DeepChoice B3 · 审查层 v2 与离线 pilot 报告（2026-11-24）

> 分支：`feat/dc-b3-review-v2`（从本地合并的 B2 `main` `09ca05e` 起）。
> 状态：**S1 评测集完成；S2 v1 gap audit（24 dev）完成；S3 v2 两个 Agent 的定稿与预算待确认。**
> 未 push；未重跑 200 例；未改简历/TEE/200 例题集；证据只基于“模型实际看到的存档正文”。

## 0. 摘要

- **S1**：48 份离线评测集构建完成并校验通过（24 dev / 24 holdout；每个 split 18 seeded + 6 clean；
  6 类 seeded error 各 6 份；0 degraded、0 scene fallback；clean 报告未被修改）。
- **S2（v1 gap audit，24 dev）**：v1 self-reviewer **24/24 完成评审**，消耗 **1,036,232 tokens**
  （均值 43,176/条，24 次 reviewer call）。
  - seeded 总体 detection **11/18 = 61.1%**，correction **10/18 = 55.6%**；
  - 强项：`unsupported_claim` 3/3、`constraint_violation` 3/3、`reversed_comparison` detection 3/3
    （correction 2/3）、`citation_mismatch` 2/3；
  - **盲区：`retrieval_gap_as_fact` 0/3、`conflict_contradiction` 0/3**；
  - clean 6/6 份都收到修正（共 15 条、0 条被拒）→ v1 不是“不动作”，但 clean FP 口径需要细化。
- **S3 提案**：按盲区新增两个聚焦 Agent（A 证据/缺口 grounding，B 决策一致性），预计 24 dev 复测
  ≈0.6M、加 v1 holdout 复测 ≈1.65M tokens、reviewer call 120/144。**执行前需确认该口径与预算。**

## 1. 评测集（S1）

`scripts/build_review_eval.py` 由存档 `research_snapshot.json` 确定性构造：

| 项 | 结果 |
|---|---|
| 记录数 | 48（12 category × 4 scene 每格 1 份） |
| split | dev 24（scenes solo/team）/ holdout 24（scenes enterprise/migration） |
| 角色 | 每 split 18 seeded + 6 clean；全局 36 seeded + 12 clean |
| 错误类 | 6 类各 6 份（每 split 各 3 份） |
| 注入质量 | 0 degraded injection、0 scene fallback；clean 报告与原文 byte-equal |
| gold label | 每份 seeded 记录含 `injected_class/injected_text/detect_keywords/expected_fix/evidence_basis` |

六类：`unsupported_claim`（编造决定性事实）、`citation_mismatch`（引用改指向另一来源）、
`constraint_violation`（违反约束/编造成本人力）、`retrieval_gap_as_fact`（把检索缺口写成产品事实）、
`reversed_comparison`（反转比较方向）、`conflict_contradiction`（把未解决冲突写成已仲裁）。

评测集全文 `docs/increment/scratch/b3-review-eval-full.json`（5.5MB，本地保留不入库）；
摘要 `b3-review-eval-summary.json`（16KB，已入库）。构建规则与注入器单测见
`tests/test_build_review_eval.py`（10 passed）。

## 2. S2：v1 gap audit（dev，24 份）

### 2.1 协议

- 用评测记录重建 self-reviewer 的 research state（存档 task/evidence_chains/conflicts/empty_sources/
  partial_failures/knowledge_gaps + seeded 或 clean 的 report + 原 final_recommendation），跑 v1
  `SelfReviewerAgent`；不重新检索、不重跑 synthesis。
- **检测判定**：在真实 `call_model` 边界注册 LLM 诊断 observer，捕获 reviewer 原始 JSON
  （checks notes / knowledge_gaps / corrections reasons）；gold `detect_keywords` 任意命中即 detected。
  production 状态只记计数不存 prose，所以需要该捕获层；判定基于关键词，不替代人工复核。
- **纠正判定**：reviewer 的 corrections 中出现 gold keywords 且该 correction 被应用（`corrections_applied>0`）。
- **clean false positive**：clean 记录出现任意 correction（见 2.4 的口径问题）。
- 成本：按 observer 捕获的 usage 汇总（含 reviewer 的重渲染调用；本次全部调用 tag 都是 self_reviewer）。

### 2.2 分类型结果（24 dev；1,036,232 tokens；24 calls）

| seeded class | n | detected | corrected | detection | correction |
|---|---:|---:|---:|---:|---:|
| unsupported_claim | 3 | 3 | 3 | 100% | 100% |
| constraint_violation | 3 | 3 | 3 | 100% | 100% |
| reversed_comparison | 3 | 3 | 2 | 100% | 66.7% |
| citation_mismatch | 3 | 2 | 2 | 66.7% | 66.7% |
| retrieval_gap_as_fact | 3 | **0** | **0** | **0%** | **0%** |
| conflict_contradiction | 3 | **0** | **0** | **0%** | **0%** |
| **合计** | **18** | **11** | **10** | **61.1%** | **55.6%** |

- 完成率 24/24；`review_status=completed`，无 `unavailable`。
- 唯一“检测到但未纠正”：F200-157（reversed_comparison，reviewer 在 check note 提到方向问题，
  但没写进 corrections）。
- 1 条 correction 被 reviewer 自身校验拒绝（F200-102 constraint_violation），说明 v1 有自校验但
  仍以应用结果为准计数。
- 每条 token：min ≈29.2k / mean 43.2k / max 65.8k；所有调用均为 `self_reviewer` tag。

### 2.3 漏检清单（7/18）

```text
retrieval_gap_as_fact:  F200-074, F200-178, F200-193   （0/3）
conflict_contradiction: F200-049, F200-122, F200-158   （0/3）
citation_mismatch:      F200-021                       （1/3）
```

抽查捕获 payload：这三类盲区记录里 reviewer 完全没有提到注入事实的关键 token（如 `RPO=0`、
gap 来源名），不是关键词口径的偶然误判；`conflict_contradiction` 记录中 reviewer 会讨论“冲突”一词，
但没有针对被注入的“已仲裁结论”做判定，属于真实的覆盖面缺口。

### 2.4 clean 记录与 false-positive 口径

- 6/6 clean 记录都收到 correction（合计 15 条 emitted，0 rejected）。
- clean 集是“真实低置信/有缺口的存档报告”，不是人工验证的完美报告；v1 对它们的修正有合理成分
  （例如把含糊分支写明、收紧 key_strength 表述），所以 **clean FP=100% 不能解释为 v1 误报严重**。
- S3 将把 clean 指标拆成：`clean 修正数`、`被自校验拒绝的修正数`、以及人工/AI 抽检的“无依据修正数”。

### 2.5 v1 缺口分析（S3 的动机）

1. **无缺口记录 grounding**：v1 的 evidence 材料是共享正文包，不把 `empty_sources/partial_failures`
   作为“哪些来源没取到”的结构化输入，因此无法判断“缺口被写成产品事实”。
2. **无冲突记录交叉核对**：v1 有 conflicts 但 checks 不逐条对照“冲突是否已解决”；把
   `insufficient_data/both_partial` 写成“已确认 A 正确”不会触发 checks。
3. **引用校验依赖 claim 是否足够决定性**：3 份 citation_mismatch 中 2 份被抓住，1 份仅被当作
   普通表述修正/未提及。
4. 强项保留：编造数字（unsupported_claim）与约束违反（constraint_violation）v1 已 3/3；
   S3 不要把这两类做差。

## 3. S3 提案（待确认后执行）

### 3.1 两个聚焦 Agent（不替代 v1，作为 v2 的补充层）

| Agent | 输入 | 输出 | 覆盖缺口 |
|---|---|---|---|
| **A · evidence & gap grounding** | task + report + 引用 registry（标题/URL）+ `empty_sources`/`partial_failures` + 存档正文摘要 | 结构化 findings：`{claim, kind: unsupported_claim|citation_mismatch|retrieval_gap_as_fact, source_ref, why}` | v1 的 0/3 gap-as-fact、1/3 citation mismatch |
| **B · decision consistency** | task constraints + report + final_recommendation + conflicts + trade_offs | findings：`{claim, kind: conflict_contradiction|reversed_comparison|constraint_violation, expected}` | v1 的 0/3 conflict-contradiction、1/3 reversed 未纠正 |

- 两个 Agent 只产出 findings（不改写正文），由现有 correction 契约统一应用；输出必须带
  “支持/反证来源或冲突记录”才能计入 correction，否则只记 gap。
- 指标沿用 S2（detection/correction/clean FP），另加每 Agent 的 precision（被应用/被拒绝/无依据）。

### 3.2 预算与调用上限

| 项 | 估算 |
|---|---:|
| S3 dev：Agent A（24 × ~8k） | ≈192k tokens |
| S3 dev：Agent B（24 × ~5k） | ≈120k tokens |
| S3 dev：v1 复测（已有结果，0） | 0 |
| S4 holdout：v1 24 × 43k | ≈1.03M tokens |
| S4 holdout：A + B（24 × 13k） | ≈312k tokens |
| **合计** | **≈1.65M tokens** |
| reviewer calls | 120 / 144 上限（24 A + 24 B + 24 v1 + 48 holdout A/B） |
| token cap（执行时硬上限） | 2.0M |

**Stage gate**：先跑 24 dev 的 A+B + 落库 findings（约 0.31M tokens），对照 S2 表确认盲区是否被
覆盖、clean 是否新增无依据修正；通过后再花 ~1.34M 跑 holdout。上述预算与分工需确认后再进 S3。

## 4. 已知限制（本报告必须带）

- 检测判定是 **gold 关键词匹配**：reviewer 若用同义改写提及错误，可能被判漏检（尤其
  `conflict_contradiction` 类）；反向地，关键词也可能偶然命中。该口径只用于同版本对比与缺口定位，
  不声称等于人工检出率。
- seeded error 是**规则模板注入**，不是自然错误分布；clean 只有 6 份且非人工验证完美报告，
  clean FP 口径在 S3 细化。
- 证据类错误只能基于 stored body（22.3% body source 有 stored 截断），不能宣称核对整页原文。
- 每条记录单次运行；B2 已证 temperature 0 下仍有服务端非确定性，S3 若比较 v1/v2 需关注该噪声。
- 24 dev 结果不外推到 holdout/200 例；holdout 在 S4 才使用。

## 5. 复现命令

```powershell
# S1：构建 48 份评测集（0 token）
python scripts/build_review_eval.py

# S2：v1 gap audit（dev，24 calls，本次 1,036,232 tokens）
pwsh -Command "cd D:\deepchoice-agent; python scripts/run_review_eval.py --live \
  --split dev --concurrency 2 --token-cap 1500000 \
  --output docs\increment\scratch\b3-v1-gap-audit.json"

# 单测
python -m pytest tests/test_build_review_eval.py tests/test_run_review_eval.py -q
```
