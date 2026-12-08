# Ascend Apex Hub

为 Ascend Apex 研发团队准备的知识协同与治理服务。Hub 接收知识候选和证据，供后续审查与版本化发布。原 Skill 继续负责本地算子研发流程。

当前版本是开发骨架，提供 FastAPI、PostgreSQL 17、Alembic 迁移和 Docker Compose。首个迁移建立默认私有的 `spaces` 表。认证、候选收件、治理、发布和 MCP 接入属于后续阶段。

## 本地启动

需要 Docker 和 Docker Compose v2。首次运行时生成本地数据库密码。

```sh
cp .env.example .env
# 将 .env 的 POSTGRES_PASSWORD 替换为 openssl rand -hex 24 生成的值
docker compose up --build --wait
curl -fsS http://127.0.0.1:8000/health/live
curl -fsS http://127.0.0.1:8000/health/ready
```

Compose 在 PostgreSQL 就绪后执行 `alembic upgrade head`，迁移成功后启动 API。默认只在 `127.0.0.1:8000` 提供 API，数据库端口留在容器网络内。可通过 `.env` 的 `APEX_HTTP_PORT` 更换本地端口。

| 路径 | 行为 |
| --- | --- |
| `/health/live` | API 进程可响应时返回 200 |
| `/health/ready` | 数据库查询成功时返回 200，数据库不可用时返回 503 |
| `/docs` | FastAPI 交互式接口说明 |

用 `docker compose down` 停止服务，数据库卷会保留。Compose 配置面向本地开发。

## 开发验证

需要 uv 和 Python 3.12。冒烟测试还需要 `curl` 和 `openssl`。

```sh
uv sync --locked
uv run --locked ruff check
uv run --locked ruff format --check
uv run --locked alembic upgrade head --sql
bash tests/smoke.sh
```

冒烟测试使用独立 Compose 项目和临时卷，覆盖迁移、私有默认值、服务存活、数据库断开时的 503，以及数据库重启后的就绪恢复。

## 仓库结构

| 路径 | 内容 |
| --- | --- |
| `app/` | ASGI 入口、健康探针、数据库连接和基础模型 |
| `migrations/` | Alembic 迁移环境和迁移版本 |
| `tests/smoke.sh` | PostgreSQL 17 与 HTTP 冒烟测试 |
| `.github/workflows/ci.yml` | GitHub Actions 检查 |
| `docs/architecture.md` | 数据边界、接口方向与后续验证 |
