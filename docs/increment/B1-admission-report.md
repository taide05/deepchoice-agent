# DeepChoice B1 · 有界准入、背压与每客户端并发（2026-11-24）

> 分支：`feat/dc-b1-admission`（从 `main` 的 `8722978` 起，即 B0 文档提交之后）。
> 状态：B1 实现与本地验证完成，**本地 commit，未 push**。
> 依赖基线：B0 预检（`docs/increment/B0-baseline-2026-11-24.md`）；两个前置修复
> `8431089`（benchmark env）与 `55be433`（run-boundary 测试拓扑），B0 文档提交 `8722978`。
> 本轮没有 push、没有重跑 200 例、没有改简历/TEE/200 例题集、没有改证据预算或审查逻辑。

## 1. 目标与范围（对应实施计划第 5 节）

一次突发 N 个 `POST /research` 原本会立即启动 N 条检索/LLM 管线，没有全局上限、没有排队、
没有每客户端并发限制；慢 SSE 订阅者的事件历史无界。B1 增加：

- 全局同时运行上限、FIFO 等待队列（实时队列位置）、排队超时；
- 每客户端运行上限与 running+queued（pending）上限；
- 明确的 HTTP 语义：200 started / 200 queued / 503 queue_full / 429 client_concurrency /
  429 client_pending / 503 draining（后四者带 `Retry-After`）；
- 排队态在 status/stream/cancel 三个接口上的完整语义；
- 事件缓冲有界 + 历史截断显式通知；
- 排队任务不在 POST 时创建 SQLite checkpointer / orchestrator，调度后才创建（resume 同样）。

默认关闭：`DEEPCHOICE_MAX_ACTIVE_RESEARCH=0` 时行为与 B1 前完全一致（每个请求立即 started，
无队列、无 429/503）。这是“默认不改变单实例行为”的验收前提。

## 2. 改动文件

| 文件 | 改动 |
|---|---|
| `src/deepchoice/server/admission.py`（新增，~430 行） | `AdmissionSettings`（env 解析+校验）、`AdmittedRun`、`AdmissionRejected`、`AdmissionController`（FIFO 队列、全局/每客户端上限、排队超时、取消、draining、统计 snapshot） |
| `src/deepchoice/server/app.py` | POST /research 接入准入；status 增加 queued/queue_timeout(retryable)；stream 支持 queued/resuming 等待 + `history_truncated`；cancel 支持 queued；resume 走同一准入（排队时延后创建 checkpointer/orchestrator）；`_emit`/`_append_bounded_event` 有界事件缓冲；lifespan 启动 `start_accepting()`、关闭 `begin_draining()`；`_run_research` finally 释放名额（只释放一次） |
| `src/deepchoice/server/security.py` | 抽出 `client_identity(request)`（API-key hash / IP），限流中间件与准入控制共用同一客户端定义；限流行为不变 |
| `tests/test_admission_control.py`（新增，10 tests） | 控制器单测：全局上限/FIFO、每客户端运行与 pending 上限、取消排队、排队超时、draining、默认关闭、释放幂等、启动失败释放、env 解析与回退 |
| `tests/test_research_routes.py`（+10 tests） | 路由级：queue_full 503+Retry-After、client_concurrency/client_pending 429、queued status/stream、queue_timeout retryable、取消排队、draining、排队不建 checkpointer、失败释放名额、事件缓冲截断+history_truncated |
| `tests/conftest.py` | autouse fixture：测试间重置进程级准入控制器（避免 lifespan shutdown 的 draining 泄漏到后续测试） |
| `tests/test_run_boundaries.py` | 适配“服务端在 dispatch 前分配 task_id”：StubOrchestrator 使用传入 thread_id，测试按响应 task_id 读 run record（语义不变） |
| `scripts/load_admission.py`（新增） | 调度器负载脚本：真实 ASGI app + 真实准入 + **假 runner**（不发 LLM/Tavily），60 请求/30 客户端×2，输出 JSON + 一行摘要 |
| `README.md` / `.env.example` | 增加 6 个配置项说明 + “Admission control (feature-flagged)”章节 + 负载脚本命令 |
| `docs/increment/scratch/b1-load-admission.json` | 负载脚本证据 |

`src/` 中只改了 `server/` 三个文件；检索/证据预算/自审/编排节点未动。

## 3. 环境变量与 HTTP 契约

| 变量 | 默认 | 说明 |
|---|---:|---|
| `DEEPCHOICE_MAX_ACTIVE_RESEARCH` | 0 | 0 = 关闭准入（历史行为）；>0 = 全局同时运行上限 |
| `DEEPCHOICE_MAX_QUEUED` | 0 | 等待队列上限（0 = 不排队） |
| `DEEPCHOICE_MAX_ACTIVE_PER_CLIENT` | 1 | 每客户端运行上限（0 = 不限） |
| `DEEPCHOICE_MAX_PENDING_PER_CLIENT` | 2 | 每客户端 running+queued 上限（0 = 不限） |
| `DEEPCHOICE_QUEUE_TIMEOUT_S` | 600 | 排队超时（秒），超时任务 failed + `queue_timeout` + `retryable=true` |
| `DEEPCHOICE_EVENT_BUFFER_MAX` | 1000 | 每任务 SSE 事件缓冲上限；终止事件永不丢弃；迟到订阅者先收到 `history_truncated` |

演示/负载配置：`MAX_ACTIVE=2, MAX_QUEUED=8, MAX_ACTIVE_PER_CLIENT=1, MAX_PENDING_PER_CLIENT=2`。

| 场景 | 响应 |
|---|---|
| 有空位 | `200 {"status": "started"}`（与 B1 前一致） |
| 有队位 | `200 {"status": "queued", "queue_position": N}` |
| 全局队列满 | `503 {"detail": "queue_full"}` + `Retry-After` |
| 每客户端运行超限 | `429 {"detail": "client_concurrency"}` + `Retry-After` |
| 每客户端 pending 超限 | `429 {"detail": "client_pending"}` + `Retry-After` |
| 服务停止中 | `503 {"detail": "draining"}` + `Retry-After` |
| queued 时 status | `status="queued"`, `queue_position`, `queue_wait_s`, `queue_timeout_s` |
| queued 时 stream | 先发 `queued` 事件，等待开始/取消/超时，不提前结束 |
| 排队超时 | `status="failed"`, `error="queue_timeout"`, `retryable=true`，SSE 终止错误事件 |

## 4. 关键设计决策（与计划的差异及理由）

1. **调度无等待、无需 asyncio.Condition**：`submit()`/`release()` 在事件循环内同步完成
   检查+变更（中间没有 await），天然原子，不会与其他请求交错；队列用 `deque` 维护 FIFO，
   `queue_position()` 实时计算。计划里的 Condition 是为“调用方等待名额”设计的，本实现
   是“立即返回 started/queued”，因此不需要。dispatcher 回调在释放名额时同步触发，
   应用负责 `asyncio.create_task` 真正启动。
2. **事件缓冲在 app 层统一实现**：`entry["events"]` 单一事件源 + **每个 `/stream` 订阅者一个独立
   有界唤醒队列**（`entry["subscribers"]` 集合，单队列 maxsize 16）。`_append_bounded_event` 先丢
   最旧的普通进度事件、保留全部 `__error__` 终止事件、记录 `events_dropped_total`；stream 在重放前
   发 `history_truncated`，并按丢弃数量重定基线，不会跳过存活事件。`_wake()` 广播到所有订阅队列：
   普通 tick 满队时合并，终止哨兵满队时先清空该订阅者的旧 tick 再写入（永不丢）；没有订阅者时
   不排队、不积累。没有只给事件源设 maxsize（计划也指出那样不够）。**修订**：早期实现是全体
   订阅者共用单个队列，两个 `/stream` 并发订阅同一任务时终态唤醒只能到达其中一个，另一个会永久
   等待；现已改为每订阅者独立队列（见 10 节 F10），重放/截断语义不变。
3. **resume 路径**：resume 必须先打开 checkpointer “探测待恢复节点”才能判定可恢复（现有语义），
   这一步保留；探测通过后走准入：started 时复用该连接创建 orchestrator；queued 时关闭探测连接、
   只登记排队，并在真正调度时再创建 checkpointer/orchestrator。resume lock 在排队期间保持，
   防止并发 resume；超时/取消/draining 时释放。
4. **per-client 检查顺序**：运行上限 → pending 上限 → 全局空位 → 队列满。因此在“每客户端运行上限=1”
   时，同一客户端在第一个请求 running 期间的第二个请求得到 `client_concurrency`；要触发
   `client_pending` 需要该客户端没有 running、但已排队到 pending 上限（负载脚本的探针按这个构造）。
   这解释了计划负载验收里 “预期 rejected=50 queue_full” 的偏差：演示配置下实际是
   **48 queue_full + 2 client_concurrency**（见 5.3 实跑数据）。
5. **注册表/职责边界**：准入控制器不碰检索、LLM、快照存储；所有昂贵资源由 app 在调度时创建。
   损坏状态（dispatcher 抛异常）会释放名额并把任务标记为失败（`start_failed`），不会泄漏 slot。

## 5. 验证结果（真实输出，2026-11-24）

### 5.1 定向测试

```text
$ $env:PYTHONPATH='D:\deepchoice-agent\docs\increment\scratch'; $env:PYTEST_PLUGINS='b0_tmpfix'
$ python -m pytest tests/test_run_boundaries.py tests/test_resume_attempts.py tests/test_resume_endpoint.py tests/test_admission_control.py tests/test_research_routes.py -q -p no:cacheprovider --basetemp=docs\increment\scratch\pytest-tmp-b1e
87 passed, 3 skipped, 1 warning in 51.62s
```

- 3 个 skip 是 B0 记录的沙箱 `taskkill` 能力 skip（非 B1 问题）。
- 新增/改动测试全部通过；resume 既有测试（`test_resume_attempts.py`、`test_resume_endpoint.py`）无回归。

### 5.2 全量测试

```text
$ $env:PYTHONPATH='D:\deepchoice-agent\docs\increment\scratch'; $env:PYTEST_PLUGINS='b0_tmpfix'
$ python -m pytest -q -p no:cacheprovider --basetemp=docs\increment\scratch\pytest-tmp-b1full2
1024 passed, 4 skipped, 2 warnings in 106.96s (0:01:46)
```

- 对比 B0 基线（修复后）`1005 passed, 4 skipped`：新增 20 个测试（admission 10 + 路由 10），
  并修正 1 个因“服务端分配 task_id”而适配的既有测试；0 failed。
- 4 skipped = 3 个沙箱 taskkill 能力 skip + 1 个既有 skip；本机正常 shell 下预期
  `1025 passed, 1 skipped`（1005 基线在正常 shell 为 1008 passed；+20 新测试；-3 能力 skip 转真实执行）。
- 静态检查：`python -m pyflakes src\deepchoice\server\admission.py src\deepchoice\server\app.py
  src\deepchoice\server\security.py tests\test_admission_control.py tests\test_research_routes.py
  scripts\load_admission.py` → exit 0；`git diff --check` → exit 0。

### 5.3 调度器负载测试（假 runner，非模型延迟）

```text
$ python scripts/load_admission.py --json-out docs/increment/scratch/b1-load-admission.json
admission load summary: 60 requests, accepted=10 (2 started + 8 queued),
rejected=50 {'client_concurrency': 2, 'queue_full': 48},
queue wait p50=1.557s p95=2.057s,
active peak=2 (cap 2), queued peak=8 (cap 8),
all accepted terminal=True, client_pending 429=True
--- scheduler load test, fake runner, NOT model latency
```

完整 JSON（`docs/increment/scratch/b1-load-admission.json`）关键字段：

| 指标 | 实测值 | 说明 |
|---|---|---|
| 请求数 | 60（30 客户端 × 2，`x-api-key` 区分客户端） | 与计划一致 |
| accepted | 10（2 started + 8 queued） | 等于 max_active+max_queued |
| rejected | 50（48 `queue_full` + 2 `client_concurrency`） | 见 4.4 顺序说明；计划写“50 queue_full”，实际分解已记录 |
| 队列等待 p50 / p95 | 1.557s / 2.057s | 假 runner 0.5s/例，2 槽 → 5 波 |
| active 峰值 | 2（cap 2） | 不超全局上限 |
| queued 峰值 | 8（cap 8） | 不超队列上限 |
| 所有 accepted 有终态 | 10/10 complete | `all_accepted_terminal=true` |
| client_pending 探针 | 第 3 个请求 `429 client_pending` | 2 个持有槽的客户端占满 active 后，新客户端排队 2 个后第 3 个被 pending 限制拒绝 |
| 总耗时 | 3.62s | 调度器行为测试 |

该数字只说明**调度行为**（准入/排队/拒绝/等待/峰值/终态），不是模型延迟，也不能用于对外性能声明。

## 6. 验收对照（计划第 5 节测试清单）

| 计划验收项 | 覆盖 |
|---|---|
| 全局上限：max_active=2，提交 5 个，恰好 2 running、3 queued、位置正确 | ✅ `test_global_cap_queue_and_fifo_dispatch`（单元） |
| 每客户端运行上限：同 key 第 2 个 429 client_concurrency；另一 key 可进 | ✅ 单元 + `test_per_client_concurrency_429`（路由） |
| 每客户端 pending 上限：1 running + 1 queued 后第 3 个 429 client_pending | ✅ 单元 + `test_per_client_pending_429`（路由） |
| 队列满：max_queued=1，第 3 个 503 queue_full + Retry-After | ✅ `test_global_cap_queue_and_queue_full` |
| 取消 queued：移除、cancelled、名额/pending 不泄漏 | ✅ 单元 + `test_cancel_queued_removes_it_without_consuming_a_slot` |
| 排队超时：短超时任务 failed、queue_timeout、retryable、active 归零 | ✅ 单元 + `test_queue_timeout_is_a_terminal_retryable_failure` |
| 失败释放：runner 抛异常后 active 释放、后续任务能启动 | ✅ `test_failed_run_releases_the_slot` + `test_dispatcher_failure_frees_the_slot` |
| checkpointer 延迟创建：queued 任务不调用 `_get_sqlite_saver` | ✅ `test_queued_request_does_not_open_the_checkpointer` |
| 排队流式：queued 时发 queued 事件并等待 | ✅ `test_queued_status_and_stream_waits` |
| 事件缓冲：超限合并进度、done/error 可达、history_truncated | ✅ `test_event_buffer_is_bounded_and_announces_truncation` |
| 停止服务：新请求 503 draining、已排队任务有终态 | ✅ `test_draining_refuses_new_work_and_fails_queued_tasks` |
| 不丢任务：accepted 最终都有 complete/failed/cancelled | ✅ 负载脚本 `all_accepted_terminal=true` |

## 7. 已知限制（对外表述必须带）

- **单进程内存态**：准入/队列是 uvicorn 单 worker 进程内状态；多 worker 或重启后队列不保留
  （重启时 draining 会给排队任务终态）。不是分布式调度器。
- **负载数字不是模型延迟**：`scripts/load_admission.py` 用假 runner，指标只覆盖调度行为。
- **重试语义**：429/503 带 `Retry-After`，但客户端需自行重试；服务端不自动重排。
- **排队任务没有持久化 run record**：排队期间任务只在内存中（id/task/client/入队时间）；进程崩溃
  会丢失排队任务（不产生“假完成”）。这是有意的取舍，B1 不引入队列持久化。
- **resume 探测**：排队前仍需打开一次 checkpointer 读取待恢复节点（只读探测），随后关闭；
  排队等待期间没有连接。
- **事件截断只影响历史重放**：SSE 订阅者若晚到且历史超限会先收到 `history_truncated`，不假装完整。
- **沙箱差异**：本机 DSH 沙箱下 3 个 `taskkill` 相关测试走能力 skip；正常 Windows shell 下会真实执行。

## 8. 复现命令

```powershell
# 定向测试
cd D:\deepchoice-agent
$env:PYTHONPATH='D:\deepchoice-agent\docs\increment\scratch'; $env:PYTEST_PLUGINS='b0_tmpfix'
python -m pytest tests/test_admission_control.py tests/test_research_routes.py tests/test_resume_attempts.py tests/test_resume_endpoint.py tests/test_run_boundaries.py -q -p no:cacheprovider --basetemp=docs\increment\scratch\pytest-tmp-b1

# 全量
python -m pytest -q -p no:cacheprovider --basetemp=docs\increment\scratch\pytest-tmp-b1full

# 调度器负载（假 runner，不发 LLM）
python scripts/load_admission.py --json-out docs\increment\scratch\b1-load-admission.json

# 演示配置跑真实服务（可选，会调用真实检索/LLM；本地验证时未跑）
$env:DEEPCHOICE_MAX_ACTIVE_RESEARCH='2'; $env:DEEPCHOICE_MAX_QUEUED='8'
$env:DEEPCHOICE_MAX_ACTIVE_PER_CLIENT='1'; $env:DEEPCHOICE_MAX_PENDING_PER_CLIENT='2'
uvicorn deepchoice.server.app:app --host 127.0.0.1 --port 8000
#   POST /research 超过 2 个并发任务 → 第 3+ 个 queued；队列满 503 queue_full
#   GET /research/{id}/status → queued 时带 queue_position / queue_wait_s
#   POST /research/{id}/cancel → 取消排队任务
```

## 9. 结论与下一步

- B1 的“有界准入、背压、每客户端并发”已实现并通过 1024 passed / 0 failed 全量测试与调度器负载
  验收；默认关闭，不改变现有单实例行为。
- 未做：B2（证据预算 v2；按裁决在 B2 开始时把 `EVIDENCE_INPUT_BUDGET_CHARS` fallback 统一到 32k）、
  B3（审查 v2；先全离线 pilot）、B4（性能，可选）。
- 本报告与代码只做本地 commit，**未 push**；下一代性能/质量结论不引用本报告的调度数字。

## 10. Review 跟进（2026-11-24，提交后）

B1 提交后做了一轮自审（计划对照 + 失败路径推演 + 测试/负载复核），发现并处理：

| # | 严重度 | 问题 | 处理 |
|---|---|---|---|
| F1 | 中 | SSE 唤醒队列无界：每事件一个哨兵，长期无订阅者会积累；计划明确要求不能只限 `entry["events"]` | 已修：有界队列（16）+ `_wake()` 合并旧 tick；终止哨兵先清空再写入，永不丢；新增饱和测试 |
| F2 | 中 | 名额泄漏：准入通过后、创建 checkpointer/orchestrator 抛异常时全局/客户端名额不释放（POST 与 resume started 两条路径） | 已修：失败路径 `release()`；新增“启动失败后下一次请求可被接纳”测试 |
| F3 | 低 | 测试重置未取消排队超时的 expiry task（teardown 残留 pending task） | 已修：`reset_for_tests()` 取消 expiry；fixture 多轮 cancel/gather |
| F4 | 低 | queued 的 SSE 事件里 `queue_position` 是 POST 时刻快照，迟到订阅者看到的位置偏旧 | 已改：POST 不再冻结 queued 事件；`/stream` 在订阅时发实时快照（position/wait/timeout/resume）；测试断言订阅时位置 |
| F8 | 低 | 缺少准入观测端点 | 已加：`GET /admission` 只读返回 `admission` 计数 + `queue`/`active` 明细（仅 task_id/位置/等待/续跑标记，不含任务正文） |
| F5 | 低 | `_append_bounded_event` 溢出时每次 O(limit) 拷贝；默认 1000 可接受 | 保留，未改（若 profiling 显示热点再换 deque） |
| F9 | 说明 | 队列不持久化；进程崩溃丢排队任务（不会给假完成） | 保留，已文档化 |
| F10 | 中 | 全体 `/stream` 订阅者共用单个唤醒队列：同一任务两个并发订阅时，终态只唤醒其中一个，另一个永久等待（SSE 挂起） | 已修：每订阅者独立有界队列（`entry["subscribers"]`）；`_wake()` 广播；无订阅者不积累；订阅生成器 finally 移除自己；新增“双订阅者都收到 `__done__`/错误终态”“关闭后 subscribers 清空”“无订阅者不增长”测试 |

Review 后的验证（2026-11-24）：

```text
定向（admission + research routes）：30 passed
全量：1028 passed, 4 skipped, 0 failed in 152.01s
pyflakes：exit 0；git diff --check：exit 0
```

`GET /admission` 的响应形状（默认关闭时仍可调用，返回 enabled=false 与空队列）：

```json
{"admission": {"enabled": true, "active": 1, "queued": 1, "accepted": 2, "...": "..."},
 "queue": [{"task_id": "...", "queue_position": 1, "queue_wait_s": 0.42,
            "resumed": false, "resume_attempt": 1}],
 "active": [{"task_id": "...", "running_s": 3.1, "resumed": false, "resume_attempt": 1}]}
```

## 11. 真实服务端到端验证（2026-11-24，已执行）

用户同意后在真实 uvicorn 上跑了一次端到端验证（不是 ASGI/TestClient 模拟）：

- 服务配置：`DEEPCHOICE_MAX_ACTIVE_RESEARCH=1`、`MAX_QUEUED=2`、`MAX_ACTIVE_PER_CLIENT=1`、
  `MAX_PENDING_PER_CLIENT=3`、`QUEUE_TIMEOUT_S=120`；`CHROMA_PATH`、`DEEPCHOICE_OUTPUT_DIR`
  指向 scratch（不写共享 outputs），共享 `.env` 由 profile 的 `DEEPCHOICE_ENV_FILE` 加载。
- 唯一真实 case：`FastAPI vs Flask for a small REST API`（预计 1 例成本；实际 **87,622 tokens**，
  decision_status=conditional，confidence=medium，report 32,169 chars）。
- 协议：1 个真实 case 运行中，另发 2 个请求使其排队 → 第 4 个 `503 queue_full`；
  同 key 第 2 个请求 `429 client_concurrency`；GET `/admission` 显示 active=1/queued=2；
  排队任务 status 带 position/wait/timeout；真实 uvicorn SSE 首个事件是 `__queued__`（含实时候位）；
  取消两个排队任务（不消耗模型调用）；等真实 case 完成；最后 `/admission` active=0/queued=0。

结果（两次运行：**第一轮 10/12 + 续跑 3/3**；第一轮只有本报告的文字记录，没有独立 JSON
证据文件，因此不能从仓库单独复核；续跑 3 项有 `b1-live-validation-postcheck.json`）：

- 第一次运行：10/12 项 PASS（started、queued×2、503 queue_full+Retry-After、429 client_concurrency、
  admission 计数、queued status、真实 SSE queued 事件、取消排队、取消后 status）。**这 10 项目前
  没有独立 JSON，只能依据本段报告文字，不能从仓库单独复核。**
  随后验证脚本在轮询 status 时被 30s 读超时打断（单 worker 事件循环正在 conflict detection），
  并非接口缺陷；脚本已改为 120s 超时 + 重试（未来运行可直接一次跑完）。
- 续跑检查（`b1-live-validation-postcheck.json`）：3/3 PASS —— 真实 case 终态 complete、
  snapshot/report/token 已写入、`/admission` 已排空。**这是仓库内唯一可独立复核的 live 证据。**
- 过程中发现并修掉一个真实配置缺陷：`ChromaKB` 的默认库路径硬编码为 `./chroma_kb/chroma_db`，
  只有 conflict detector 读 `CHROMA_PATH`，导致共享 `.env` 里的 `CHROMA_PATH` 对本地 KB 检索不生效，
  在沙箱/只读工作区下直接报 `attempt to write a readonly database`。已改为 `CHROMA_PATH` 统一
  决定 KB 位置（显式 `db_path` 仍优先），并加 3 个单测。
- 未覆盖：优雅停机（lifespan draining）真实信号路径未在 live 测（ASGI 测试已覆盖语义）；
  单 worker 行为，不是多 worker/多实例验证。

证据：`docs/increment/scratch/b1-live-validation.py`、`b1_live_postcheck.py`、
`b1-live-validation-postcheck.json`；live 服务日志见会话记录（日志级别 warning，未落盘）。
