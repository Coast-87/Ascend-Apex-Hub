<div align="center">

# 🌐 Ascend Apex Hub

### 面向昇腾算子研发团队的知识协同、确定性治理与签名发布中枢

<p>
  <img src="https://img.shields.io/badge/Python-3.12-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python 3.12" />
  <img src="https://img.shields.io/badge/FastAPI-0.115+-009688?style=for-the-badge&logo=fastapi&logoColor=white" alt="FastAPI" />
  <img src="https://img.shields.io/badge/PostgreSQL-17%20RLS-336791?style=for-the-badge&logo=postgresql&logoColor=white" alt="PostgreSQL 17 RLS" />
  <img src="https://img.shields.io/badge/Protocol-REST%20%2B%20MCP%20stdio-7C3AED?style=for-the-badge" alt="REST + MCP" />
  <img src="https://img.shields.io/badge/Skill%20Companion-Ascend--Apex--Skill-DC2626?style=for-the-badge&logo=github" alt="Ascend-Apex-Skill" />
</p>

<p>
  <a href="#-架构全景与数据边界">架构全景</a> •
  <a href="#-核心能力矩阵">核心能力</a> •
  <a href="#-快速启动">快速启动</a> •
  <a href="#-web-管理门户">Web 门户</a> •
  <a href="#-api-与治理流程">API 与治理</a> •
  <a href="#-mcp-与-skill-客户端联动">MCP &amp; Skill</a> •
  <a href="docs/AI-INTEGRATION-GUIDE.md">AI 全流程接入教程</a> •
  <a href="#-开发验证与灾备">验证与灾备</a>
</p>

</div>

---

> **Ascend Apex Hub** 是 [**Ascend-Apex-Skill**](https://github.com/Coast-87/Ascend-Apex-Skill) 的配套团队知识中枢。它以 **PostgreSQL 17 行级安全（RLS）** 为权威底座，把分散在多台 NPU 机器与多个 Agent 中的算子实战经验、证据摘要与负优化教训，统一收敛为 **可审查、可复验、Ed25519 签名不可变发布、且支持跨版本即时撤销** 的共享知识流。

---

## 🎯 解决什么问题？

| 多机 / 多人研发痛点 | 单机本地模式 | 🌐 Ascend Apex Hub 协同模式 |
|---|---|---|
| **经验孤岛与重复踩坑** | A 同学刚踩完 `HW-021` 暗墙，B 同学的 Agent 还在同一处耗 3 轮 | **四问蒸馏一键回流**：候选与证据经幂等收件进入治理队列，发布后全队即时受益 |
| **脏经验污染知识库** | 没证据的猜测直接写入公共文档，把全队带偏 | **确定性治理 + 独立复验**：证据校验、条件范围重叠判定、复验任务租约，缺证据绝不发布 |
| **过时规则无法及时止损** | 旧版文档散落各机，某条规则被新 CANN 版本证伪后难以回收 | **不可变发布 + 撤销 Epoch**：撤销跨旧版本生效，Skill 客户端防线 4 自动将受影响方向标为 `NEEDS_REVIEW` |
| **弱网 / 断网丢知识** | 远端失联导致本轮复盘丢失或重复写入 | **SQLite Outbox + 幂等键**：`clients/skill_bridge` 本地先落盘、重连补发，同键重传幂等、异内容 409 防踩踏 |

---

## 🗺️ 架构全景与数据边界

```mermaid
flowchart LR
    subgraph Local["本地 Agent 工作区 (Ascend-Apex-Skill)"]
        Skill["Skill 工作流 · 01~05"] --> Bridge["clients/skill_bridge (SQLite Outbox + 签名校验)"]
        Agent["AI Agent / IDE"] --> MCP["app.mcp_bridge (MCP stdio)"]
    end

    subgraph Hub["Ascend Apex Hub 服务端"]
        Bridge -->|"HTTPS REST + Bearer apx_..."| API["FastAPI REST + 空间认证"]
        MCP -->|"REST 代理"| API
        Web["Web 门户 (/ · /login · /manage · #flow)"] --> API
        API -->|"非所有者角色 + 事务级 RLS"| PG[("PostgreSQL 17 权威库")]
        PG --> Worker["确定性治理 Worker (租约队列 · 冲突/范围分析 · 复验任务)"]
        Worker --> Pub["按空间串行发布器 (Ed25519 签名不可变快照 + QUICKREF)"]
        Pub --> PG
    end

    Pub -.->|"签名快照同步 & 撤销 Epoch 推送"| Bridge
```

### 三层知识边界

| 层级 | 权威位置 | 访问与治理策略 |
|---|---|---|
| **Layer 0 · 硬件只读底座** | Skill 本地包 | Hub 可登记基座版本与内容摘要，作为迁移与核验锚点 |
| **Layer 1 · 团队共享规则** | **Hub PostgreSQL & 已发布快照** | 默认私有空间隔离（RLS），由治理 Worker 审核、按空间串行发布并签名生成 `QUICKREF.md` |
| **Layer 2 · 单题本地状态** | 各团队本地算子工作区 | 源码与原始日志留在本地，仅显式筛选并脱敏后的候选与证据摘要上送 Hub |

---

## ✨ 核心能力矩阵

- **🔐 多租户私有空间与行级安全（RLS）**：Agent Token 仅存摘要；API 使用非所有者角色 `apex_api` 并通过事务局部变量绑定 `space` / `team`，连接池复用自动清理身份上下文。
- **📥 幂等收件与原子批次**：候选、证据关联、治理 Job 与审计日志在同一事务提交；四问蒸馏批次按稳定键顺序加锁，冲突整批回滚，异内容复用同幂等键返回 `409`。
- **⚖️ 确定性治理与独立复验**：内置规则引擎处理证据核验、10 维条件范围（`scope.py`）相交判定与保护规则检查；存在歧义或重叠的候选自动派生带租约的复验任务供同空间成员领取。
- **🔏 Ed25519 签名不可变发布与撤销**：发布协调器串行锁定空间、冻结知识修订与算子族模板，生成带 Ed25519 签名的不可变快照；支持跨旧版本撤销（`invalidation_epoch`）与向前生成新序号的 `rollback`。
- **🖥️ 零构建 Web 管理门户**：内置原生 HTML/CSS/JS 门户（严格 CSP 安全头），涵盖系统概览、实时知识流转拓扑图（`#flow`）、队列筛选、成员账号与 Token 自助签发。
- **🔌 MCP stdio 与零重依赖 Skill 客户端**：自带 `app.mcp_bridge`（MCP stdio）及可独立分发的 `clients/skill_bridge/`（核心传输与 SQLite outbox 仅需 Python 标准库）。

---

## ⚡ 快速启动

需要 **Docker** 与 **Docker Compose v2**。首次运行前生成本地数据库密码：

```bash
cp .env.example .env
# 将 .env 中的 POSTGRES_PASSWORD 替换为高强度随机密码（例如 openssl rand -hex 24）

docker compose up --build --wait

# 验证存活与数据库就绪探针
curl -fsS http://127.0.0.1:8000/health/live
curl -fsS http://127.0.0.1:8000/health/ready
```

> **安全默认配置**：Compose 自动执行全部 12 份 Alembic 迁移并初始化受 RLS 约束的 `apex_api` 角色；API 默认仅监听 `127.0.0.1:8000`，PostgreSQL 端口保留在容器内网不暴露到宿主机。可通过 `.env` 的 `APEX_HTTP_PORT` 与 `APEX_API_PASSWORD` 自定义端口与独立角色密码。

### 初始化私有空间与签发 Agent Token

```bash
# 1. 创建私有空间与团队（返回 space_uuid 与 team_uuid）
docker compose run --rm --no-deps migrate \
  python -m app.admin create-space demo-space demo-team

# 2. 为 Agent 签发最小权限 Token（如需领取复验可追加 --scope verification:claim）
docker compose run --rm --no-deps migrate \
  python -m app.admin issue-token <space_uuid> <team_uuid> \
  --scope knowledge:read --scope proposals:write --scope evidence:write
```

---

## 🖥️ Web 管理门户

服务启动后即可通过浏览器访问（默认 `http://127.0.0.1:8000`）：

| 路由 | 页面 / 能力 |
|---|---|
| `/` | 服务主页与系统入口 |
| `/login` | 成员账号密码登录 / Agent Token 连接入口 |
| `/manage` | **运行概览**：实时探针、当前发布版本与撤销 Epoch、治理队列状态筛选与 UUID 追踪（页面可见时每 30s 自动刷新） |
| `/manage#flow` | **知识流转全景**：可视化主流程实线与复验/快照回流虚线，支持节点详情查看、租约脉动状态与「运转动效」开关 |
| `/manage#members` | **成员与凭据管理**：团队账号维护与 `apx_...` Agent Token 自助签发 |
| `/docs` | FastAPI 交互式 OpenAPI 接口文档 |
| `/health/live` · `/health/ready` | 进程存活（`200`）与数据库就绪探针（断开时返回 `503`） |

---

## ⚙️ API 与治理流程

所有业务接口统一使用 `Authorization: Bearer apx_...` 认证，空间与团队由服务端凭据自动绑定：

| 业务环节 | REST 入口 | 说明 |
|---|---|---|
| **空间状态** | `GET /api/v1/status` | 查看当前空间版本、撤销序号与治理队列概览 |
| **证据与候选收件** | `POST /api/v1/evidence` · `POST /api/v1/proposals` · `POST /api/v1/distillation-batches` | 持久化返回 `server_received`；同键重传幂等，异内容 `409` |
| **候选追踪** | `GET /api/v1/proposals` · `GET /api/v1/proposals/{id}` | 查询治理状态与处理原因 |
| **冲突与晋升** | `POST /api/v1/conflicts` · `POST /api/v1/promotion-requests` | 申报跨题规则冲突或 `[L1] → [L2]` 晋升申请 |
| **复验任务** | `/api/v1/verification-tasks`（列表 / `claim` / `results`） | 带租约领取独立复验任务并回传实测结论 |
| **固定版本读取** | `GET /api/v1/releases` · `POST /api/v1/search` · `GET /api/v1/knowledge/{id}` | 按固定发布序号检索 10 维作用域知识与渲染文档 |
| **算子族注册表** | `POST /api/v1/families` · `GET /api/v1/families?release=<seq>` | 登记与读取版本冻结的算子族模板 |
| **撤销事件流** | `GET /api/v1/invalidations?after_epoch=0` | 客户端防线 4 监听撤销序号推进 |

### 运行治理与发布 Worker

```bash
# 仅执行确定性治理分析（不自动发布）
docker compose run --rm --no-deps migrate python -m app.worker --once
docker compose --profile governance up -d

# 在受控环境中显式启用确定性发布（需配置 Ed25519 签名私钥 APEX_SNAPSHOT_SIGNING_KEY）
docker compose run --rm --no-deps migrate python -m app.worker --once --publish
```

<details>
<summary><b>🛠️ 点击展开：常用管理员维护命令（<code>python -m app.admin</code>）</b></summary>

- **核验外部证据**：`python -m app.admin verify-evidence <evidence_uuid> --reason "..."`
- **审批新算子族**：`python -m app.admin approve-family <proposal_uuid> --reason "..."`
- **重新入队未发布候选**：`python -m app.admin requeue <proposal_uuid>`
- **吊销凭据 / 撤销条目 / 向前生成回滚发布**：`revoke-token` · `invalidate` · `rollback <space_uuid> <current_seq>`

</details>

---

## 🔗 MCP 与 Skill 客户端联动

> 🤖 **给 AI Agent / 团队成员的端到端接入指南**：详见 [**docs/AI-INTEGRATION-GUIDE.md**](docs/AI-INTEGRATION-GUIDE.md)（含决策树、MCP 15 工具清单、严格校验的 REST/Outbox JSON 模板与错误码自动恢复策略）。

### 1. 启动本地 MCP stdio 服务

```bash
export APEX_HUB_URL="http://127.0.0.1:8000"
export APEX_HUB_TOKEN="apx_your_agent_token"
uv run --locked python -m app.mcp_bridge
```

### 2. 联动 Ascend-Apex-Skill 与独立 `skill_bridge`

搭配 [**Coast-87/Ascend-Apex-Skill**](https://github.com/Coast-87/Ascend-Apex-Skill) 使用，可直接同步云端签名 `QUICKREF.md` 快照并开启云端 10 维检索与防线 4 撤销校验：

```bash
# Skill 侧一键同步签名快照并查询方向
python3 <skill_root>/scripts/kb/kb_manager.py sync-hub --op-dir <op-dir>
python3 <skill_root>/scripts/kb/kb_manager.py query-dir --op-dir <op-dir> --use-hub
```

独立客户端 `clients/skill_bridge/` 还提供完整的离线 SQLite Outbox、Ed25519 快照签名校验、固定轮次（`pin-round`）、`legacy-preview` 基线校验与防中断轮次结算（`settle-round` / `recover-round`），详见 [clients/skill_bridge/README.md](clients/skill_bridge/README.md)。

---

## 🧪 开发验证与灾备

需要 `uv`、`Python 3.12`、`curl` 与 `openssl`：

```bash
# 依赖同步、代码风格与迁移 SQL 校验
uv sync --locked
uv run --locked ruff check
uv run --locked ruff format --check
uv run --locked alembic upgrade head --sql

# 完整 PostgreSQL 17 集成测试（入库幂等 / 批次回滚 / RLS 隔离 / 发布撤销 / MCP stdio）
bash tests/integration.sh

# Compose 端到端冒烟测试（容器迁移 / 备份恢复 / 断库 503 与自动恢复）
bash tests/smoke.sh
```

- **高负载与基线回放**：设置 `APEX_LOAD_TEST=1` 启用三队各 1,000 条候选压测；设置 `APEX_TEST_BASELINE_ZIP` 指向已授权归档启用原版判定对照与重放测试。
- **逻辑备份与隔离恢复**：
  ```bash
  bash scripts/backup.sh <backup_archive_path>
  bash scripts/restore.sh <backup_archive_path> <staging_db_name>
  ```

<details>
<summary><b>📂 点击展开：完整仓库结构</b></summary>

```text
Ascend-Apex-Hub/
├── app/
│   ├── main.py                      # FastAPI 应用入口、中间件与全局异常处理
│   ├── auth.py / admin.py / db.py   # Bearer 摘要鉴权、管理 CLI、RLS 会话绑定
│   ├── intake.py / worker.py        # 幂等收件服务与治理/发布 Worker
│   ├── mcp_bridge.py                # MCP stdio 桥接服务
│   ├── api/                         # accounts · flow · health · intake · maintainer 路由
│   ├── governance/                  # 租约队列 · 确定性规则 · 10 维作用域 · 复验任务
│   ├── publisher/                   # 串行发布 · Ed25519 快照 · QUICKREF 渲染 · 算子族 · 检索
│   └── web/                         # Web 门户（home / login / index + dashboard/flow/members）
├── clients/skill_bridge/            # 独立 Skill 客户端（SQLite Outbox / 签名同步 / 轮次结算）
├── migrations/versions/             # 0001 ~ 0012 Alembic 数据库迁移（含 RLS 与角色拆分）
├── scripts/                         # backup.sh · restore.sh 逻辑备份与恢复脚本
├── tests/                           # 单元测试 · PostgreSQL 17 集成测试 · Compose 冒烟测试
├── docs/architecture.md             # 架构设计、数据边界与受控试运行清单
├── docs/AI-INTEGRATION-GUIDE.md     # AI Agent 全流程接入指南（Skill / MCP / CLI / REST）
└── docker-compose.yml / Dockerfile  # 本地一键编排（PostgreSQL 17 + Migrate + API + Worker）
```

</details>

---

<div align="center">

**Companion Server for [`Ascend-Apex-Skill`](https://github.com/Coast-87/Ascend-Apex-Skill) · Built with FastAPI & PostgreSQL 17 RLS**

</div>
