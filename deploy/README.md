# DeepChoice 部署与运维（deploy/）

> 适用对象：以 Docker Compose 部署 DeepChoice 单实例的运维/发布人员。
> 范围：启动、Prometheus 接线、滚动更新、回滚、日志与已知限制。
> 这些命令都在仓库根目录 `D:\deepchoice-agent` 下执行（PowerShell / bash 均可，路径按平台调整）。

## 1. 目录

| 路径 | 用途 |
|---|---|
| `deploy/observability/docker-compose.yml` | 观测栈：`server` + `prometheus`（不含前端） |
| `deploy/observability/prometheus.yml` | Prometheus scrape 配置：`server:8000/metrics`，`scrape_interval: 5s` |
| `deploy/observability/alerts.yml` | 两条告警规则：HTTP 5xx 比例、research run 延迟 p95 |
| `deploy/README.md` | 本文件 |

主栈（`server` + `frontend`）仍由仓库根的 `docker-compose.yml` 定义。观测栈的 `server` 是主栈
`server` 块的**刻意复制**（`build.context: ../..`；不用跨目录 `extends`，避免 Compose 对 extends 相对
路径的兼容差异）：两个文件的 server 配置是两份复制，env 需同步维护。当前共同支持的 deployment env：

| env | 默认 | 作用 |
|---|---|---|
| `DEEPSEEK_API_KEY` / `TAVILY_API_KEY` / `GITHUB_TOKEN` | 空 | 外部服务凭据 |
| `DEEPCHOICE_API_KEY` | 空（关闭） | API key 保护（`/health`、`/metrics` 除外） |
| `DEEPCHOICE_RATE_LIMIT_PER_MINUTE` | `0`（关闭） | 每分钟请求上限 |
| `DEEPCHOICE_MAX_ACTIVE_RESEARCH` | `0`（关闭） | 并发 research run 上限（准入控制 B1） |
| `DEEPCHOICE_MAX_QUEUED` | `0`（关闭） | 等待准入的 queued run 上限 |
| `RESUME_ENABLED` | `0`（关闭） | checkpoint 恢复（实验功能） |

**新增一个 deployment-wide env 时两个 compose 文件一起改**（同步清单就是上表）；只改一处会让主栈与
观测栈的行为不同。

## 2. 前置条件

- Docker Engine + Docker Compose v2 及以上：`docker compose version`
- 环境变量（或仓库根 `.env`）：`DEEPSEEK_API_KEY`、`TAVILY_API_KEY`（模板见 `.env.example`）
- 首次构建要下载完整依赖（含 torch/transformers，镜像较大、首次构建慢），之后有层缓存

## 3. 启动主栈（server + frontend）

```bash
# 构建并后台启动
docker compose up -d --build

# 查看容器与健康状态（server 达到 healthy 后 frontend 才启动）
docker compose ps

# 健康检查（server 的 healthcheck 探测的就是这个端点）
curl -sS http://127.0.0.1:8000/health
# -> {"status":"ok"}

# Prometheus 文本格式指标（无需 API key，与 /health 同级公开）
curl -sS http://127.0.0.1:8000/metrics | head -n 12
```

前端：<http://127.0.0.1:8501>；后端：<http://127.0.0.1:8000>。
`server` 的 healthcheck 间隔 30 s、`start_period` 60 s（给依赖导入留出预热时间），
`frontend` 通过 `depends_on: server: condition: service_healthy` 等后端就绪。

## 4. Prometheus 接线

### 4.1 方式 A：起独立观测栈（本仓库自带配置）

```bash
docker compose -f deploy/observability/docker-compose.yml up -d --build

# 容器状态
docker compose -f deploy/observability/docker-compose.yml ps

# scrape target 是否 up（期望 "health":"up"，job 为 deepchoice）
curl -sS http://127.0.0.1:9090/api/v1/targets

# 指标是否有数据（期望非空 result）
curl -sS 'http://127.0.0.1:9090/api/v1/query?query=deepchoice_http_requests_total'

# 告警规则是否已加载（期望两条：DeepChoiceHttp5xxRateHigh / DeepChoiceRunLatencyP95High）
curl -sS http://127.0.0.1:9090/api/v1/rules
```

Prometheus UI：<http://127.0.0.1:9090>；指标浏览 <http://127.0.0.1:9090/graph>。

> 端口冲突：观测栈和主栈都发布 `8000`，二者**不要同时起**。若希望观测栈复用主栈的
> `outputs` / `chroma_db` 数据卷，先 `docker compose down` 主栈，再用同一 compose project 起观测栈：
> `docker compose -p deepchoice-agent -f deploy/observability/docker-compose.yml up -d`。

### 4.2 方式 B：接到已有 Prometheus

把下面片段加进现有 `prometheus.yml` 的 `scrape_configs`，并让 Prometheus 能解析 `server` 这个主机名
（与 server 同 compose 网络，或改成实际地址）：

```yaml
scrape_configs:
  - job_name: deepchoice
    metrics_path: /metrics
    scheme: http
    static_configs:
      - targets: ["server:8000"]
```

告警规则可直接挂 `deploy/observability/alerts.yml` 的 `rule_files`。

### 4.3 指标速查

| 指标 | 类型 | 说明 |
|---|---|---|
| `deepchoice_http_requests_total{endpoint,status}` | counter | 按路由模板与状态码计数；未匹配路由统一归为 `endpoint="unmatched"`，label 有界、不随随机路径增长 |
| `deepchoice_http_request_latency_seconds` | histogram | 全局 HTTP 延迟，固定桶 0.1/0.5/1/5/10/30/60/120/300/600/900/1800 s |
| `deepchoice_runs_total{status}` | counter | 已分派 research run 的终态计数（complete/failed/cancelled；不含分派前的队列拒绝/超时，那些只由 `/admission` 计数） |
| `deepchoice_run_duration_seconds` | histogram | research run 墙钟耗时，同一组固定桶（600 s 桶是 p95 告警阈值的下沿） |
| `deepchoice_queue_depth` | gauge | 等待准入的 queued run 数（与 `/admission` 的 `queued` 同源） |

## 5. 滚动更新

单实例部署的“滚动更新”= 构建新镜像 → 重建容器。先留回滚点：

```bash
# 1) 记录当前镜像（compose 默认镜像名为 <project>-<service>，project 默认取目录名 deepchoice-agent）
docker compose images

# 2) 给当前 server 镜像打回滚 tag（示例 tag 名：previous）
docker tag deepchoice-agent-server:latest deepchoice-agent-server:previous

# 3) 构建新镜像并只重建 server（frontend 不动）
docker compose build server
docker compose up -d server

# 4) 验证
docker compose ps
curl -sS http://127.0.0.1:8000/health
curl -sS http://127.0.0.1:8000/metrics | head -n 5
docker compose logs --tail=50 server
```

注意事项：

- 单实例重建期间**正在跑的 research run 会中断**。开启 `RESUME_ENABLED=1` 时，失败/中断的任务可从
  其 checkpoint 恢复（见根 README 的 “Checkpoint resume” 一节）；未开启时需要重新提交。
- 更新前先归档日志（见第 7 节），否则容器重建后旧日志随容器一起消失。
- 观测栈的更新同理：`docker compose -f deploy/observability/docker-compose.yml build server` +
  `docker compose -f deploy/observability/docker-compose.yml up -d server`。

## 6. 回滚

```bash
# 用第 5 节打好的回滚 tag 覆盖 latest，然后强制重建
docker tag deepchoice-agent-server:previous deepchoice-agent-server:latest
docker compose up -d --force-recreate server

# 验证
curl -sS http://127.0.0.1:8000/health
docker compose images
```

回滚只回**镜像**；`outputs` / `chroma_db` 数据卷不回滚（新版本写过的数据不会自动降级）。
镜像名可用 `docker compose images` 或 `docker compose config --images` 确认。

## 7. 日志

容器日志走 Docker `json-file` 驱动，已限制 10 MB × 3 轮转（见 `docker-compose.yml` 的 `logging`），
不会无限增长；`server` 另外挂了 `server_logs` 卷到 `/app/logs` 供归档。

```bash
# 跟随日志
docker compose logs -f server

# 归档到 server 容器的 /app/logs（容器重建后仍保留在 server_logs 卷里）
docker compose logs --no-color server | docker compose exec -T server tee /app/logs/server-archive.log

# 查看归档
docker compose exec server tail -n 50 /app/logs/server-archive.log
```

> uvicorn 默认写 stdout，这是主要日志流；`/app/logs` 卷是运维归档位置，不同步 uvicorn 全量日志。

> **Windows 备注**：以上命令在 Linux/macOS 的 bash 或 PowerShell 7 下可直接执行。若用 Git Bash，含容器内
> 绝对路径（`/app/logs/...`）的命令需加 `MSYS_NO_PATHCONV=1` 前缀，否则 MSYS 会把路径改写成 Windows
> 本地路径；PowerShell 下归档命令写成
> `docker compose logs --no-color server | docker compose exec -T server tee /app/logs/server-archive.log > $null`。

## 8. 已知限制

- **单实例、进程内状态**：准入队列（`DEEPCHOICE_MAX_ACTIVE_RESEARCH`）在进程内存中，多副本不共享，
  因此本部署不支持水平扩容；`/metrics` 指标同样是进程内计数，重启清零、多副本不聚合。
- **`runs_total` 的口径**：只统计**已分派** run 的终态（complete/failed/cancelled）；分派前的队列拒绝/
  超时由 `/admission` 的 rejected/cancelled 计数，不进 `deepchoice_runs_total`。
- **直方图为固定桶集合**：`deepchoice_http_request_latency_seconds` 与 `deepchoice_run_duration_seconds`
  共用 0.1/0.5/1/5/10/30/60/120/300/600/900/1800 s；分位精度受桶边界限制，更细的分位需要改桶集合。
- **`/metrics` 无鉴权**：与 `/health` 同级公开（Prometheus 无需凭据即可抓取），只暴露端点/状态/计数，
  不含任务内容；暴露到公网时请放在 TLS/反代与网络白名单之后。
- **评测不在 CI 里真跑**：`tests/test_eval_contract.py` 只校验 `benchmarks/cases_formal_200.json` 的
  结构（200 例、唯一 id、12 类目、四场景分布），真实评测需要 API key/费用，仍按 `EVALUATION.md`
  的流程手工执行。
- **日志落盘**：uvicorn 日志由 Docker 日志驱动收集；`server_logs` 卷用于归档，不是 uvicorn 的文件
  handler。
- **镜像较大/首次构建慢**：依赖包含 torch/transformers/CUDA 运行库，首次 `build` 会拉取大数据量。
- **回滚不包含数据**：只回退镜像，不回退 `outputs` / `chroma_db` 中的数据。

## 9. 排障速查

| 症状 | 先看 |
|---|---|
| 容器一直 `starting`/不 healthy | `docker compose ps`、`docker compose logs server`；`/health` 是否 200 |
| frontend 起不来 | server 是否 healthy（frontend 依赖 `service_healthy`）、`API_BASE` 是否为 `http://server:8000` |
| Prometheus target `down` | 观测栈 server 是否 healthy；`docker compose -f deploy/observability/docker-compose.yml logs prometheus`；`prometheus.yml` 里 targets 是否为 `server:8000` |
| 5xx 告警 | `docker compose logs server`、`/metrics` 里 `deepchoice_http_requests_total` 的 status 分布、`/admission` |
| run 延迟 p95 告警 | `/admission` 的 active/queued 计数、外部检索源健康（根 README 的 outbound/health 说明） |
| 指标查不到 | `/metrics` 是否 200、Prometheus rule/target 状态、`docker compose -f deploy/observability/docker-compose.yml ps` |
