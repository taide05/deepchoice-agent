# DeepChoice B 增量 · 会话成果与审阅移交（REVIEW HANDOFF）

> 用途：把本次会话“按增量计划实现的内容”交给独立审阅者（人类或另一个 AI）复核。
> 仓库：`D:\deepchoice-agent`；分支 `main`。发布状态以 `git log --oneline origin/main..main` 为准
> （输出为空即已同步）；本次发布包含 27 个既有 commit + 2 个发布收口/修正 commit。
> 最后验证：普通 Windows shell `1090 collected / 1089 passed / 1 skipped`；DSH 沙箱
> `1086 passed / 4 skipped`（见 §5 复现说明）。
> 本文只描述“做了什么、证据在哪、如何复核、已知偏差”，不重复报告里的结论细节。

## 1. 覆盖结论（先给结论）

- **四个阶段 B0/B1/B2/B3 的核心交付全部完成**，且都本地合并进 `main`。
- 按计划核心交付估算：**约 95%**；若把“v2 默认上线、人工验收、200 例全量评估、48k 长文档确认”
  这类计划外/未承诺项也算入，则约 **85–90%**。
- 计划外的额外产出（均为可选项，已完成）：B2 确认集 + 重复评审、v2 feature-flag 接入、
  `CHROMA_PATH` 配置缺陷修复、benchmark runner env 修复、4 个 Windows-only 测试修复、证据归档。
- 本轮“增量审阅修复”（4 个修复 commit + 3 个文档收口 commit：`acdf754` + `451c7ee` + 本次事实修正）：
  B3 证据离线重算 + keyword audit、B1 SSE 多订阅者挂起修复、已解决冲突注入器修正、
  handoff/README/B1 live 证据口径校正。
- **明确未做**（见 §4）：200 例全量重跑、48k 长文档档的确认集、人工验收、v2 默认开启、
  证据锚点校验/第二道 judge。

## 2. 计划块 × 交付 × 证据

| 计划块 | 计划核心交付 | 状态 | 主要证据 |
|---|---|---|---|
| **B0 预检** | 基线（HEAD/测试/数据/预算/成本/凭据）、计划 vs 代码冲突、决策与执行口径 | ✅ 完成 | `docs/increment/B0-baseline-2026-11-24.md`、`B0-RESUME-STATE.md`；commit `8722978` |
| **B1 准入/背压** | 有界准入、FIFO 排队、每客户端上限、SSE 缓冲、`/admission` 观测、负载测试、真实验证 | ✅ 完成 | `src/deepchoice/server/{admission.py,app.py,security.py}`、`tests/test_admission_control.py`、`tests/test_research_routes.py`、`scripts/load_admission.py`、`B1-admission-report.md`（含 §11 真实服务两次运行：第一轮 10/12 + 续跑 3/3；第一轮 10 项无独立 JSON）；commits `3d9f2e4`→`54fe794`、`6d8ac20`、本轮 SSE 修复 |
| **B2 证据预算** | coverage 字段、离线重放 harness、12 例 × 12k/24k/32k/48k、成本/覆盖/质量、默认预算结论 | ✅ 完成（另做确认集） | `scripts/eval_evidence_budget.py`、`tests/test_evidence_budget_v2.py`、`B2-evidence-budget-report.md`；commits `e237132`、`bec4e43`、`d30b857`、`09ca05e`、`fc3ddb5` |
| **B3 审查层 v2** | 48 份离线 pilot（36 seeded/12 clean，24 dev/24 holdout）、v1 gap audit、v2 两 Agent、holdout、precision、报告 | ✅ 完成（v2 以 flag 接入，默认关） | `scripts/{build_review_eval,run_review_eval,run_review_v2_eval,rescore_review_v2_eval,review_finding_precision}.py`、`src/deepchoice/agents/review_v2.py`、`B3-review-v2-plan.md`、`B3-review-report.md`、`b3-primary-keyword-audit.json`；commits `30405e8`→`60cda05`、`0f4bd01`、本轮重算修复 |

## 3. 审阅优先级（建议按顺序）

1. **决策与口径**：`B0-baseline` §7/§14（预算生效值、计划 vs 代码冲突、D1–D5 裁决）。
2. **B1 契约**：`B1-admission-report.md` §2–§5（HTTP 状态/排队语义/缓冲区）、§11（真实服务验证：
   两次运行，第一轮 10/12 + 续跑 3/3；第一轮的 10 项在仓库里没有独立 JSON，只能依据报告文字，
   不能单独复核；续跑 3 项有 `b1-live-validation-postcheck.json`。首次中断是脚本 30s 读超时，
   不是接口缺陷）。
3. **B2 结论边界**：`B2-evidence-budget-report.md` §4.5–§4.8（覆盖是确定性主指标；成本/质量不下结论）
   + `B2-confirmation-report.md`（重复评审一致率 calibrated 54.2%，说明单次评审指标本身有噪声）。
4. **B3 结论边界**：`B3-review-report.md` §3–§5（v2 高召回低精度；precision 是等量分层样本均值
   ≈0.83、按 pool 加权派生 ≈0.78（非总体加权 precision）；建议 flag + 规则 gate，不直接自动
   改报告；关键词数字由 `scripts/rescore_review_v2_eval.py` 离线重算，report/summary/result
   三者同源）。v2 代码看 `src/deepchoice/agents/review_v2.py` 与
   `src/deepchoice/agents/self_reviewer.py` 中 `_review_v2_enabled`/`_precision_gate`/`_run_review_v2`
   （规则 gate：非空 `evidence_ref`、置信度、最多 3 条、citation_mismatch 仅 advisory；
   没有证据锚点校验、没有第二道 judge）。
5. **测试与回归**：`tests/`（新增 4 个 B3 测试文件 + B2/B1 相关测试 + `test_review_v2_rescore.py`）。

## 4. 已知偏差 / 未完成项（审阅者应重点挑战）

1. **v2 默认关闭**：`REVIEW_V2_AGENTS` 默认 0；live 流水线行为与 token 成本不变。计划要求的是
   “v2 审查层”，本会话交付为离线评测 + flag 接入；若计划要求默认上线，则属于未完成。
2. **B2/B3 质量结论故意缺位**：B2 单次评审噪声大（重复一致率 54.2%），B3 precision 是 AI 辅助
   单 judge 30 条**等量分层**抽样（gold_matched/clean/other_seeded 各 10 条），样本均值 24/29
   ≈0.83，**不是按 findings 分布加权的总体 precision**；按当前 findings pool 加权的派生估计
   ≈0.78（派生值，未重跑 judge）。没有人工验收。不要把报告里的 calibrated/C4 数字当作最终质量结论。
3. **B3 的 144 reviewer calls 恰好用满**（24 v1 dev + 48 v2 dev + 24 v1 holdout + 48 v2 holdout）；
   precision 复核的 30 次 judge 调用**不计入**该上限——若计划把 judge 也计入，则超限。
   离线重算 / keyword audit 不调用模型，不占 reviewer call。
4. **未做**：200 例全量重跑（计划约束本来就不允许）、48k 长文档档确认集、v2 live 观测端点、
   人工/AI 评审集成（多次 judge 或评审集成）、证据锚点校验/第二道 judge。
5. **证据可复现性**：完整大文件（B0 审计 2.4MB、B2/B3 全量 run JSON）**本机保留、不入库**
   （见 `docs/increment/SCRATCH.md`）；审阅者只能看到入库摘要 + 重建脚本，重跑需要 API 预算
   （B2+B3 会话内合计约 1,070 万 tokens，见 §6）。B3 的关键词指标可由已保存 findings 离线重算，
   不需要 API 预算。
6. **环境差异**：普通 Windows shell 全量 = `1090 collected / 1089 passed / 1 skipped`（唯一 skip
   是 `tests/test_frontend_obs.py` 的 streamlit 导入缺陷）；DSH 沙箱 = `1086 passed / 4 skipped`
   （沙箱运行时 + 临时 pytest 插件 `b0_tmpfix.py`；4 skip = 3 个 taskkill 能力检测 + 1 个既有
   streamlit skip）。审阅者应在普通 Windows shell 复跑确认。
7. **B0 初始测量 vs D1 裁决**：B0 实测 effective 预算是 24k 并建议 24k；用户后来选择 **32k**。
   报告已记录该决策，审阅时请对照原计划文本确认这是有意的用户裁决而非实现漂移。
8. **B1 真实验证**：单 worker、两次运行（第一轮 10/12 + 续跑 3/3）；第一轮 10 项在仓库里没有独立
   JSON，不可单独复核；优雅停机 draining 未在 live 测（ASGI 测试覆盖）。
9. **提交都在本地，无 PR/远端评审记录**；`.env` 从未打印/提交，共享数据目录未被修改（B1 live 用 scratch）。
10. **B3 证据口径已离线重算（本轮修复）**：旧报告与 summary 的主关键词数字互相矛盾（报告 14/18、
    15/18 vs 分项相加 16/18；dev summary 还是更早的 any-keyword 口径 18/18）。现由
    `scripts/rescore_review_v2_eval.py` 从已保存 findings 离线重算（0 token、不调用模型），
    dev/holdout 的 claim 口径（primary 在 finding claim）均为 **16/18**、primary anywhere 均
    **17/18**；旧数字作废。primary keyword audit 显示 36 份 seeded 中 19 份的 primary 在原报告
    已出现（citation/gap/reversed 三类 6/6），因此 matched 是 recall 上限而非严格定位命中率。
11. **B1 SSE 多订阅者挂起（本轮修复）**：旧实现全体订阅者共用单个唤醒队列，同一任务两个
    `/stream` 并发订阅时终态只能唤醒其中一个，另一个永久等待；已改为每订阅者独立有界队列并广播，
    新增“双订阅者都收到 `__done__`/错误终态”“关闭后 subscribers 清空”“无订阅者不增长”测试。
12. **B3 冲突注入器修正（本轮修复）**：已解决冲突（`A_correct`/`B_correct`）的旧注入文本与记录
    一致（不是错误）；现反转 accepted/rejected 使文本与记录相反。当前 6 份 conflict 记录都是
    `both_partial`/`insufficient_data`，因此无需重跑评测，修正用于防止未来数据误标。

## 5. 复现 / 复核命令

```powershell
cd D:\deepchoice-agent
git log --oneline origin/main..main          # 发布前 27 + 2 个发布收口/修正 commit = 29；push 后输出为空
git diff --stat origin/main..main             # 改动面
git status --short                            # 应为空（大证据文件已 gitignore）

# 全量测试（普通 Windows shell；不要用沙箱的 b0_tmpfix）
pytest -q                                     # 普通 Windows：1090 collected / 1089 passed / 1 skipped
                                              # DSH 沙箱（+b0_tmpfix）：1086 passed / 4 skipped
python -m pyflakes src/ tests/ scripts/build_review_eval.py scripts/rescore_review_v2_eval.py
git diff --check

# B3 关键词指标离线重算（0 token、不调用模型；report/summary/result 同源）
python scripts/rescore_review_v2_eval.py --eval docs/increment/scratch/b3-review-eval-full.json `
  --result docs/increment/scratch/b3-v2-dev-eval.json `
  --summary-out docs/increment/scratch/b3-v2-dev-eval-summary.json
python scripts/rescore_review_v2_eval.py --eval docs/increment/scratch/b3-review-eval-full.json `
  --result docs/increment/scratch/b3-v2-holdout-eval.json `
  --summary-out docs/increment/scratch/b3-v2-holdout-eval-summary.json
```

## 6. 成本台账（会话内实际 token，来自各 run JSON/日志）

| 阶段 | 项目 | tokens |
|---|---|---:|
| B0 | 1 例 smoke | 48,335 |
| B1 | 真实服务验证（1 例） | 87,622 |
| B2 | 12×4 全量 | 3,140,459 |
| B2 | 重复运行 12 run | 734,243 |
| B2 | 48 份 AI 评审 | 653,045 |
| B2 | 确认集 24 run + 两次评审 | 2,424,839 |
| B3 | v1 dev gap audit | 1,036,232 |
| B3 | v2 dev | 791,824 |
| B3 | v1 holdout | 919,435 |
| B3 | v2 holdout | 775,666 |
| B3 | precision 复核 | 76,636 |
| B3 | 离线重算 + keyword audit（本轮） | 0 |
| **合计** | | **≈10.7M tokens** |

## 7. 建议审阅者回答的问题

- B1 的准入语义（200 started/queued、503 queue_full、429 client_concurrency、cancel、draining）
  与代码/测试是否一致？SSE 有界缓冲是否真的防住慢消费者？每订阅者独立唤醒队列是否覆盖
  “同一任务多个并发 `/stream`”的终态与错误终态？
- B2 的“32k 默认不降”是否被数据支持？coverage 指标定义（visible_ratio/omitted_sources/
  decision_window_hits）有没有被误用成质量指标？
- B3 的 seeded eval 构造是否公平（注入模板、clean 集定义、关键词判定）？v2 recall 数字是否被
  宽松匹配夸大（报告已同时给出 detected / primary-in-claim / primary-anywhere / any-keyword
  四种口径与 primary keyword audit）？precision 0.83 的等量分层抽样是否足以支持“flag+gate”建议？
- 是否存在“测试按实现写”的循环论证（尤其 B1 路由测试、B3 评分测试）？
- 报告的限制是否覆盖了：stored body 截断、单 run 非确定性、AI judge 噪声、构造集不外推、
  0 degraded 仅模板层、注入语义未逐条人工验证？
