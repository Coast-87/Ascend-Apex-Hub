# Ascend Apex Hub

为 Ascend Apex 研发团队准备的知识协同与治理服务。Hub 接收知识候选和证据，供后续审查与版本化发布。原 Skill 继续负责本地算子研发流程。

当前开发版包括私有空间、Agent 凭据、候选与证据收件、确定性治理、复验任务、不可变发布、MCP stdio 和独立 Skill 客户端。治理 Worker 默认只记录审查结果。知识发布需要显式启用确定性发布，并通过证据与保护规则检查。

## 本地启动

需要 Docker 和 Docker Compose v2。首次运行时生成本地数据库密码。

```sh
cp .env.example .env
# 将 .env 的 POSTGRES_PASSWORD 替换为 openssl rand -hex 24 生成的值
docker compose up --build --wait
curl -fsS http://127.0.0.1:8000/health/live
curl -fsS http://127.0.0.1:8000/health/ready
```

Compose 在 PostgreSQL 就绪后执行迁移，创建受 RLS 限制的 `apex_api` 角色，然后启动 API。默认只在 `127.0.0.1:8000` 提供 API，数据库端口留在容器网络内。通过 `.env` 的 `APEX_HTTP_PORT` 更换本地端口，通过 `APEX_API_PASSWORD` 设置独立的 API 数据库密码。

| 路径 | 行为 |
| --- | --- |
| `/health/live` | API 进程可响应时返回 200 |
| `/health/ready` | 数据库查询成功时返回 200，数据库不可用时返回 503 |
| `/docs` | FastAPI 交互式接口说明 |

用 `docker compose down` 停止服务，数据库卷会保留。Compose 配置面向本地开发。

## Web 管理页

服务启动后打开 [运行概览](http://127.0.0.1:8000/manage)。API 和数据库探针可直接查看。连接空间后，可查看当前团队的治理队列、当前版本与撤销序号，以及最近候选的状态和处理原因。支持按状态筛选、按 UUID 查询和手动刷新。用下方的 `issue-token` 命令签发凭据时，管理页只需 `--scope knowledge:read`。凭据保留在当前页面内存中，页面可见时每 30 秒刷新一次。

[知识流转全景](http://127.0.0.1:8000/manage#flow) 用实线连接主流程，用虚线标记复验、快照同步和本地知识回流。点击节点可查看职责和上下游关系。连接空间后，收件、治理、发布、知识库和复验节点显示当前团队的数据。客户端队列、快照同步和工作区状态留在本地客户端。

治理节点在有有效任务租约时脉动。图上沿线的短动画表示两次成功刷新之间发现了新收件、复验变化或新发布。可用「运转动效」开关暂停，页面也会遵循系统的减少动态效果设置。

## 空间与知识流程

使用开发环境的管理员连接创建私有空间。`create-space` 返回后续命令所需的空间和团队 UUID。

```sh
docker compose run --rm --no-deps migrate python -m app.admin create-space demo-space demo-team
docker compose run --rm --no-deps migrate python -m app.admin issue-token <space_uuid> <team_uuid> \
  --scope knowledge:read --scope proposals:write --scope evidence:write
```

将签发的 Agent token 通过本地环境变量 `APEX_HUB_TOKEN` 提供给客户端。REST 使用 `Authorization: Bearer`，空间和团队由服务端凭据确定。需要领取复验时，在签发阶段添加 `verification:claim`。

| 操作 | 入口 |
| --- | --- |
| 查看当前空间与队列 | `GET /api/v1/status` |
| 接收证据摘要 | `POST /api/v1/evidence` |
| 接收候选或四问批次 | `POST /api/v1/proposals`、`POST /api/v1/distillation-batches` |
| 查候选状态 | `GET /api/v1/proposals`、`GET /api/v1/proposals/{id}` |
| 申报冲突或晋升 | `POST /api/v1/conflicts`、`POST /api/v1/promotion-requests` |
| 领取和提交复验 | `/api/v1/verification-tasks` 下的列表、`claim` 和 `results` |
| 固定版本读取 | `/api/v1/releases`、`/api/v1/search`、`/api/v1/knowledge/{id}` |
| 算子族登记和读取 | `POST /api/v1/families`、`GET /api/v1/families?release=<seq>` |
| 获取撤销事件 | `GET /api/v1/invalidations?after_epoch=0` |

`server_received` 表示候选、证据或批次已持久化。重传时复用相同幂等键与内容。异内容复用同键返回 409。

算子族候选由维护者用 `python -m app.admin approve-family <proposal_uuid> --reason ...` 审批。新版快照固定该版族注册表与模板。更新已有族时，候选应携带当前版本和族修订号。

```sh
# 运行一次不发布的治理，或通过 governance profile 常驻运行
docker compose run --rm --no-deps migrate python -m app.worker --once
docker compose --profile governance up -d

# 供隔离沙箱使用的确定性发布 Worker
docker compose run --rm --no-deps migrate python -m app.worker --once --publish
```

证据摘要先由受信任操作员检查，再调用 `python -m app.admin verify-evidence <evidence_uuid> --reason ...` 记录核验。已处理且尚未发布的候选可用 `requeue` 重新进入队列。`revoke-token`、`invalidate` 和 `rollback` 由同一管理员入口执行。撤销后，可以对当前版本执行 `rollback <space_uuid> <current_seq>`，生成应用最新撤销的新版快照。

## MCP 与 Skill

`uv run --locked python -m app.mcp_bridge` 启动本地 MCP stdio 服务。它经 REST 调用同一私有空间，环境变量 `APEX_HUB_URL` 默认指向本地 API。`APEX_HUB_TOKEN` 由 MCP 主机通过进程环境注入。

独立 Skill 客户端提供 `legacy-preview`、四问批次 outbox、签名快照同步、固定轮次与 `settle-round`。Hub 发布进程使用 `APEX_SNAPSHOT_SIGNING_KEY` 指向 Ed25519 PEM 私钥，并设置 `APEX_SNAPSHOT_SIGNING_KEY_ID`。客户端使用可信公钥校验。运行方式和配置见 [Skill 客户端说明](clients/skill_bridge/README.md)。

## 开发验证

需要 uv 和 Python 3.12。冒烟测试还需要 `curl` 和 `openssl`。

```sh
uv sync --locked
uv run --locked ruff check
uv run --locked ruff format --check
uv run --locked alembic upgrade head --sql
bash tests/integration.sh
bash tests/smoke.sh
```

集成测试使用独立 PostgreSQL 实例，覆盖入库幂等、批次回滚、RLS 隔离、租约、发布与撤销及真实 MCP stdio。Compose 冒烟测试覆盖容器启动、迁移、默认私有、逻辑备份恢复、数据库断开时的 503，以及数据库重启后的就绪恢复。

可用 `APEX_LOAD_TEST=1` 启用三队各 1,000 条候选的测试。将 `APEX_TEST_BASELINE_ZIP` 指向已授权的 v1.1.0 ZIP 可启用原版判定对照和重放测试。

本地数据库可用 `bash scripts/backup.sh <新归档路径>` 导出。用 `bash scripts/restore.sh <归档路径> <新暂存数据库>` 将归档恢复到同一 PostgreSQL 实例的独立数据库。生产恢复使用独立故障域、加密备份与连续 WAL 归档，并验证发布版本与恢复代次。

## 仓库结构

| 路径 | 内容 |
| --- | --- |
| `app/` | REST、认证和收件、治理、发布、管理命令与 MCP stdio |
| `migrations/` | Alembic 迁移环境和迁移版本 |
| `clients/skill_bridge/` | 可独立运行的 Skill I/O 适配器和只读基线核验 |
| `tests/` | PostgreSQL 17 集成测试、客户端回归和 Compose 冒烟测试 |
| `.github/workflows/ci.yml` | GitHub Actions 检查 |
| `docs/architecture.md` | 数据边界、接口方向与后续验证 |

真实团队接入前需核定共享许可、Skill Hook 兼容性、生产角色和备份恢复流程。当前环境默认私有，跨队共享策略处于预留状态。
