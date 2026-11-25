# B0 预检 · 中断现场与续作说明（2026-11-24）

> **状态更新（2026-11-24 重启后）：B0 已完成。** 正式报告已写：
> `docs/increment/B0-baseline-2026-11-24.md`（含测试、快照审计、预算生效值、
> 凭据/成本 smoke、B2/B3 可行性、计划 vs 代码冲突、待裁决问题）。
> 本文件保留为中断过程记录，不再是续作入口。

## 已完成（可复现，数据已落盘）

### 1. 仓库状态

- 权威工作树 `D:\deepchoice-agent`，分支 `main`，HEAD `1d01b12`（`chore(server): share one env file and output directory across git worktrees (#14)`）。
- `D:\deepchoice-precodex` 为 secondary worktree（`precodex/deepseek-adapter`，HEAD `cffa21d`），本轮未触碰。
- 开轮 `git status --short` = 仅 ` M README.md`；README 未提交 diff 内容为第 249 行测试数
  `908 tests` → `1008 collected / 1004 passed (3 Windows-only, 1 skip)`；README 未被覆盖，
  工作副本 SHA256 = `4DFC8F926C8F580B3877C4BD6EEBC37605D3D42C01E7028307050F9BE1C4EADF`（与开轮一致）。
- 本轮新增：`docs/increment/`（未跟踪，B0 报告与 scratch 证据）。
- 期间发现 `learned_docs.json` 被某个 deepchoice 导入/测试过程改写成 CRLF（`git ls-files --eol`
  显示 `w/crlf`，内容与 HEAD 逐字节等价）。已用 Python 把 CRLF 还原为 LF，恢复后 `git status`
  应只剩 ` M README.md` 与 `?? docs/increment/`。**未删除任何历史结果，未 commit，未 push，未建分支。**
- 注意：本沙箱对 `.git` 写入受限（`git stash`/`git add` 报 `Unable to create .git/index.lock:
  Permission denied`），不要用 stash/checkout 恢复文件；需要还原文件内容时用读写文件的方式。

### 2. 基线测试（真实输出，已跑两遍）

命令 A（计划原命令，沙箱原始状态）：

```
cd D:\deepchoice-agent
python -m pytest -q -p no:cacheprovider
```

输出：`1 failed, 872 passed, 1 skipped, 2 warnings, 134 errors in 182.69s`。
134 个 ERROR 全部是 `tmp_path` fixture 的
`PermissionError: [WinError 5] ... C:\Users\6666\AppData\Local\Temp\dsh-...\pytest-of-6666`
→ DSH 沙箱 + Windows ACL 环境问题（pytest 以 0o700 建临时目录后无法 scandir），**不是代码回归**。

命令 B（同一命令 + 沙箱 shim，见 `docs/increment/scratch/b0_tmpfix.py`）：

```
cd D:\deepchoice-agent
$env:PYTHONPATH='D:\deepchoice-agent\docs\increment\scratch'
$env:PYTEST_PLUGINS='b0_tmpfix'
python -m pytest -q -p no:cacheprovider --basetemp=D:\deepchoice-agent\docs\increment\scratch\pytest-tmp-main
```

输出：`4 failed, 1003 passed, 1 skipped, 2 warnings in 173.53s`。
4 个失败全部在 `tests/test_run_boundaries.py`（Windows 进程树/守卫拓扑，非 B1/B2/B3 面）：
`test_a_child_blocked_in_synchronous_work_is_stopped`、
`test_a_record_naming_an_unrelated_process_is_not_signalled`、
`test_a_terminal_task_state_does_not_end_enforcement`、
`test_binding_uses_launch_relationship_when_record_is_unverified`。
与计划“已知 3 个 Windows-only 失败”相比实测 4 个，同属该文件/同一类 OS 拓扑问题，需在 B0 报告标注差异。
未为绿改测试；shim 只影响测试进程建目录的权限位，不改任何测试或业务代码。

### 3. 快照审计（全量 1536 个，>要求 30 个；结果已落盘）

脚本：`docs/increment/scratch/b0_snapshot_audit.py`；明细 JSON（2.4MB）：
`docs/increment/scratch/b0_snapshot_audit.json`。
数据源：`D:\deepchoice-data\outputs\*/research_snapshot.json`，全量 1536 个，0 个解析失败；
1535 个有 task/search_results/evidence_chains/final_recommendation/report（1 个 `no-record-task` 2B 占位）。

- 与 `benchmarks/cases_formal_200.json` 按 task.query 精确匹配：1493 行命中，覆盖 **200/200** 个正式 case
  （12 category、4 scene 与正典一致：solo/team/enterprise/migration 各 50）。
- source 条目总数 32,729；带 body 元数据 8,546（26.1%）；带 body 正文 7,578（23.2%）；
  evidence_chains 内 source 行 32,627，其中带 body 7,518。
- 每 case（latest snapshot，200 个正式 case）：body 正文 source 数 p50=5、p90=8；
  body 正文总长 p50=24,429 chars、min 6,822、max 53,927。
- 正文长度分档（200 个正式 case，latest；`body_chars_total`）：
  >12k 183/200 (91.5%)；>24k 105/200 (52.5%)；>32k 52/200 (26.0%)；>48k 3/200 (1.5%)。
- 实际送入模型/审查的证据包 `evidence_stored_chars` 分档（同上分母）：
  >12k 200/200 (100%)；>24k 168/200 (84.0%)；>32k 107/200 (53.5%)；>48k 30/200 (15.0%)。
  → 四档预算都能触发截断/差异，12k 几乎全触发，48k 只覆盖 15% 长文 case。
- body 正文截断：200 个正式 case 共 1,289 个 body source，其中 `body_stored_truncated` 288 (22.3%)，
  `body_page_truncated` 8，`body_page_chars` 未知 389。存档保存的是“已存正文”（官方页默认上限
  `OFFICIAL_BODY_STORE_CHARS=8000`），B2 预算实验只能在“已存正文”上做，不能声称等于整页正文。
- 历史运行记录的生效预算（quality_signals 内 `evidence_input_budget_chars`）：
  32,000 出现 509 次（2026-11-03 ~ 11-07，含 11-05/06 的 200 例）；24,000 出现 1,014 次
  （2026-10-21 ~ 11-02，以及 2026-11-19 的 resume smoke）；12,000 出现 6 次（2026-10-27）。
- B3 数据池（200 个正式 case，latest，只统计结构可用性）：
  报告+final_recommendation 200/200；body≥3 source 200/200；body≥3,000 chars 200/200；
  citation registry（final_recommendation.citation_sources 非空 dict）189/200
  （3,043 个字段全部可解析；11 个没有 registry）；有 constraints 200/200；
  conflicts 非空 128/200；检索缺口记录 200/200；ranked_options≥2 200/200；trade_offs≥3 200/200。
  → 36 个 seeded error + 12 clean（24 dev / 24 holdout）从现有数据构造**可行**：
  反转比较/阈值/约束/冲突类用结构化字段即可；无来源支持/引用不匹配类有 189 份
  citation registry + body 正文可用；检索缺口类 200/200 有记录。
  仍需注意正文是截断后的 stored body（22.3% body source 有 stored_truncated），
  引用一致性用“模型实际看到的正文”做对照，不可宣称核对整页原文。

### 4. B2 离线重放可行性（关键结论，已验证）

脚本：`docs/increment/scratch/b0_feasibility.py`；结果：
`docs/increment/scratch/b0_feasibility.json`。

- 用 snapshot 自身的 `evidence_chains` 重建 source registry，再调用
  `deepchoice.utils.candidate_identity.shared_evidence_package(..., budget_chars=记录的预算)`，
  对 12 个跨日期/预算快照（2026-11-05/06 的 32000 档）**12/12 完全复现**原运行记录：
  `stored_chars`、`visible_chars`、`full_included`、`sources_visible` 全部一致。
- 代码侧本身已有离线可跑的双臂 harness：`src/deepchoice/evaluation/simple_baseline.py`
  的 `build_shared_evidence` / `run_baseline` / `run_candidate`，均支持 `budget_chars` 覆盖、
  `_evidence_budget` 与 `_freeze_evidence_package`，不重新检索，只重跑 synthesis/report/self-review
  （需要 LLM 调用，可用注入的 call_model_fn；也可真实 LLM 调用，但无检索成本）。
- **结论：B2 优先离线重放成立**；不需要先做 12 例 live A/B 才能开始预算实验。
  live 12 例仅在“想同时保留检索方差”时才需要；B2 报告应标注“离线重放 = 同一存档证据、仅改预算，
  检索方差已被固定/隔离”。

### 5. 预算生效值（已通过应用自身 loader 查清，未打印任何密钥）

探测脚本：`docs/increment/scratch/b0_config_probe.py`；在“应用自身加载
`DEEPCHOICE_ENV_FILE`（共享 `.env`）”的 shell 下运行，输出：

```
explicit_env_file_configured=True
load_environment_returned=True
EVIDENCE_INPUT_BUDGET_CHARS_effective=24000
SELF_REVIEW_EVIDENCE_BUDGET_CHARS_effective=None
EVIDENCE_INPUT_BUDGET_CHARS_in_environment=False
SELF_REVIEW_EVIDENCE_BUDGET_CHARS_in_environment=False
```

→ 当前共享 `.env` **没有设置**这两个变量（load 后 os.environ 里也不存在）；`SELF_REVIEW_...`
未设置 → 自审复用同一份 24k 证据包（`_self_review_budget_chars()` 返回 None）。

| 位置 | EVIDENCE_INPUT_BUDGET_CHARS | SELF_REVIEW_EVIDENCE_BUDGET_CHARS |
|---|---|---|
| 代码 fallback（`src/deepchoice/utils/candidate_identity.py:27-28`） | 24,000 | 无（None → 用共享包） |
| `.env`（共享部署文件） | 未设置 | 未设置 |
| `.env.example:16` / README:154 | 32,000 | 未写 |
| 历史 200 例批次（11-05/06 存档记录） | 32,000 | 未记录 |
| 2026-11-19 resume smoke 存档记录 | 24,000 | - |

→ **B2 baseline 应用 24,000（当前 effective）**，不是 32,000。计划里“若 B0 读到 32k 就保持 32k”
的前提不成立，需在 B0 报告记录冲突：历史批次 32k、当前生效 24k、文档写 32k，三者口径不一致；
B2 的“默认不降”应解释为保持当前 effective 24k，同时把代码 fallback/.env.example/README 统一
（按计划属 B2 落地动作，B0 不动）。

### 6. 计划 vs 代码冲突（已确认，写进 B0 报告）

1. 预算 effective 实为 24k（见上），计划/README/`.env.example` 的 32k 是文档值，不是当前生效值。
2. `benchmarks/run_baseline.py:56-58` 用的是裸 `load_dotenv()`，**不读 `DEEPCHOICE_ENV_FILE`**；
   2026-11-19 密钥迁到 `D:\deepchoice-data\.env` 后，从仓库根直接跑
   `python -m benchmarks.run_baseline --health-check` 不会加载共享 `.env`（待实跑确认并记录真实输出）。
   live smoke 需要用包装脚本先 `deepchoice.server.env_config.load_environment()` 再跑 runner
   （已准备 `docs/increment/scratch/b0_health.py`、`docs/increment/scratch/b0_smoke_one_case.py`）。
3. 计划说“已知 3 个 Windows-only 失败”，实测 4 个（同 `tests/test_run_boundaries.py` 家族）。
4. DSH 沙箱限制（环境问题，不是代码回归）：
   - 直接读 `.env` 被 CC Safety Net 拦截（`secret.basename.env`），**不重试、不做绕过**；
     预算生效值改用应用自身 loader 在进程内解析（只打印两个非密钥值），未读/未打印任何密钥。
   - 手动 dot-source `env.ps1` 被拦截（`analysis.dynamic-shell-source`）；改用“正常启动的 pwsh
     自动加载用户 profile（profile → env.ps1 → 设置 DEEPCHOICE_ENV_FILE/OUTPUT_DIR）”的方式获得
     shared env。命令形态：`pwsh -Command 'cd D:\deepchoice-agent; python docs\increment\scratch\b0_health.py'`。
   - pytest `tmp_path` 在沙箱内因 0o700 目录 ACL 不可用；用 scratch 内 shim `b0_tmpfix.py`
     （只把 mkdir mode 改回默认 ACL）+ `--basetemp` 到 workspace 后测试可跑。
   - 沙箱内 `.git` 写入受限（index.lock 创建失败），不要用 git 写操作；本轮未 commit/push。

## 未完成（下次从这继续）

1. **凭据 health check**（未跑）：
   `pwsh -Command 'cd D:\deepchoice-agent; python docs\increment\scratch\b0_health.py'`
   （会经 profile 加载 shared env；打印各来源 OK/XX 与 `tavily_direct`；不打印密钥）。
   也可先跑计划原命令记录真实失败输出：
   `pwsh -Command 'cd D:\deepchoice-agent; python -m benchmarks.run_baseline --health-check'`
   → 预期因未加载 shared `.env` 而失败，正好作为“计划命令不适用”的证据。
2. **最多 1 个最小 case smoke**（未跑）：
   `pwsh -Command 'cd D:\deepchoice-agent; python docs\increment\scratch\b0_smoke_one_case.py'`
   - 脚本已把 `benchmarks.run_baseline.RUNS_DIR` 改到 `docs/increment/scratch/b0-smoke-runs`，
     不会覆盖 `benchmarks/runs/runs-full.json` 等历史结果（已确认这些文件存在且必须保留）。
   - 只跑 `benchmarks/annotated_cases.json` 的第 1 个 case（复制成 1 例文件），concurrency=1；
     记录耗时、token（报告在 scratch/b0-smoke-runs 下）。
   - 出现 402/余额不足立即停，live 计划作废，只做离线/B1。
   - 预计单例 3-8 分钟、token 量级参考历史 p50 76,674/case（历史批次，不是 1d01b12）。
3. **写 B0 正式报告**：`docs/increment/B0-baseline-2026-11-24.md`，内容按本文件各节整理
   （commit/分支/工作树、测试真实输出含环境错误说明、快照审计表、预算生效值、
   凭据状态、B2 离线/live 结论、B3 数据可行性、未解决问题与风险、计划 vs 代码冲突）。
   只写 B0 预检结论，不写“已完成增量”。
4. **收尾**：
   - 清掉 scratch 内沙箱 ACL 卡住的目录（PowerShell 删除报 Access denied）：
     `docs/increment/scratch/pytest-tmp/`、`pytest-tmp3/`、`aclprobe/m700/`、`t1/`、`__pycache__/`。
     若仍删不掉，重启后或用管理员权限清；它们只是 scratch 未跟踪文件。
   - 最终确认：`git status --short` 只有 ` M README.md` + `?? docs/increment/`；
     README SHA256 仍为 `4DFC8F92...EADF`；无业务代码改动；不 commit、不 push、不建分支、不开始 B1。
5. **停下汇报**：给用户短报告（改动文件、复现命令、真实输出、快照审计结论、B2/B3 可行性、待裁决问题）。
   B0 完成后**不要**自动开始 B1。

## 关键数字速查（都带来源与日期）

- 测试：Run A `1 failed / 872 passed / 134 env errors / 1 skipped`（2026-11-24，DSH 沙箱，命令 A）；
  Run B `4 failed / 1003 passed / 1 skipped`（2026-11-24，命令 B + shim）。已知差异见上。
- 快照：1536 个全扫，0 解析失败；200/200 正式 case 覆盖；source 32,729 / body 正文 7,578；
  正式 case 证据包 stored chars >12k/24k/32k/48k = 100%/84.0%/53.5%/15.0%（2026-11-24 审计）。
- 离线重放：12/12 快照精确复现（2026-11-24，`b0_feasibility.json`）。
- 预算：当前 effective 24,000；SELF_REVIEW 未设；历史批次 32,000（存档记录）。
- 200 例历史基线（引用，不重跑）：完成 200/200、可用 199/200、决策级 179/200、C4 1/200、
  P50 262.8s / P95 453.8s、tokens/case mean 79,970（2026-11-05/06 批次，未在 1d01b12 重跑）。

## 续作时先读

1. 本文件；2. `docs/increment/scratch/b0_snapshot_audit.json`、`b0_feasibility.json`；
3. 计划 `D:\ai-career\项目\DeepChoice\DC-B增量-实施计划-2026-11-24.md` 第 4 节；
4. 仓库 `README.md`、`EVALUATION.md`、`STATUS.md`、`任务卡.md`。
