<div align="center">

# Ascend Apex Platform

### 零 LLM 确定性控制面 · 昇腾 CANN 9.1.0 算子战队冲榜协同平台

<p>
  <img src="https://img.shields.io/badge/Python-3.12-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python 3.12" />
  <img src="https://img.shields.io/badge/FastAPI-0.115+-009688?style=for-the-badge&logo=fastapi&logoColor=white" alt="FastAPI" />
  <img src="https://img.shields.io/badge/PostgreSQL-17%20RLS-336791?style=for-the-badge&logo=postgresql&logoColor=white" alt="PostgreSQL 17 RLS" />
  <img src="https://img.shields.io/badge/MCP-Streamable%20HTTP%20%2Fapi%2Fmcp-7C3AED?style=for-the-badge" alt="Remote MCP" />
  <img src="https://img.shields.io/badge/Control%20Plane-Zero%20LLM%20%26%20Zero%20Cookie-059669?style=for-the-badge" alt="Zero LLM & Zero Cookie" />
</p>

<p>
  <a href="#-架构全景与硬安全红线">架构全景</a> •
  <a href="#-3-tab-战队工作台">Web 工作台</a> •
  <a href="#-remote-streamable-http-mcp-接口">Remote MCP</a> •
  <a href="#-核心-rest--sse-接口">REST &amp; SSE</a> •
  <a href="#-apex-edge-通用边缘客户端">apex-edge CLI</a> •
  <a href="#-数据库迁移与本地测试">迁移与测试</a> •
  <a href="#-生产部署与反代配置">生产部署</a>
</p>

</div>

> 本分支启用 [H10 材料保护](docs/material-policy.md)与 [H11–H12 管理端与灰度迁移](docs/probe-migration-rollout.md)。使用私有平台 API、MCP 或内部 Runner 前需先配置空间身份。主号和探针号提测默认关闭，部署方可[按通道授权](docs/material-policy.md#judge-channels)。主号诊断与外部模型对话仍关闭。

---

> **Ascend Apex Platform** 是面向昇腾（910B / CANN 9.1.0）算子竞赛团队的多机多 Agent 协同中枢。服务端严格遵循 **Zero-LLM Control Plane**（全链路确定性 Python + PostgreSQL 17 RLS，零大模型 API 调用）与 **Zero CANNJudge Cookie in DB**（评测凭证仅留本地提测机，绝不上云、绝不入库）。

---

## 🗺️ 架构全景与硬安全红线

```mermaid
flowchart LR
    subgraph Agents["本地 AI Agent / IDE"]
        Thin["极薄 SKILL.md (<=75 行)"] --> MCPClient["Remote MCP Client"]
    end

    subgraph Edge["本地边缘节点 (clients/apex_edge.py)"]
        NPU["NPU Worker (910B 单卡串行评测)"]
        Sub["Local Submitter (Probe / Main · 本地 Cookie 直连 CANNJudge)"]
    end

    subgraph Platform["Ascend Apex Platform 控制面 (Zero-LLM)"]
        API["FastAPI REST + SSE (/api/v1/*) + Remote MCP (/api/mcp)"]
        Web["战队工作台 (/login · /join/:code · /manage)"]
        PG[("PostgreSQL 17 + RLS (apex.space_id / apex.team_id)")]
        Snap["不可变快照库 (SHA-256 + 防穿越)"]
        Engine["确定性引擎: 排榜去噪 · 分桶租约 · CAS · 相关性门禁 · 6门禁 Skill 热演化"]
        Web --> API
        API --> Engine
        Engine --> PG
        Engine --> Snap
    end

    MCPClient -->|"Streamable HTTP + OAuth / Agent Token"| API
    NPU -->|"轮询 EvalJob / 回传门禁与 PMU"| API
    Sub -->|"轮询仲裁队列 / 回传得分与 h/v"| API
```

### 核心安全与治理不变量

1. **Zero-LLM Control Plane**：服务端不引入任何 LLM SDK 或推理调用；排榜离群值裁切（IQR/MAD）、ROI 路由、分桶租约、CAS 乐观锁、防死循环单向升级（`L1 → L4 → SATURATED → HALT_FOR_HUMAN`）、相关性门禁（Spearman $\rho$ / Kendall $\tau_b$）、6 条件主号自动晋升/回滚与 6 门禁 Skill 热更新全部由确定性 Python + PostgreSQL 事务执行。
2. **Zero CANNJudge Cookie in DB**：所有 `/api/v1/judge/*` Pydantic Schema 均启用 `extra="forbid"`，任何携带 `cannjudge_auth` / `cookie` 字段的请求会被 FastAPI 直接以 `422` 拒绝；`clients/apex_edge.py` 仅读取并上报脱敏后的 `cookie_expires_at` 与末 4 位掩码 `user_id`。
3. **PostgreSQL 17 事务级 RLS 强隔离**：API 角色使用非所有者 `apex_api`（`apex_hub_api` / `apex_hub_worker` 策略分离），每次请求通过 `set_config('apex.space_id', ...)` 与 `set_config('apex.team_id', ...)` 锁定租户边界，跨战队零可见性。
4. **严格 CSP 与零构建 Web UI**：`/login`、`/join/{code}`、`/manage` 全部零内联脚本/样式、零外部 CDN，响应头强制 `default-src 'none'; script-src 'self'; style-src 'self'`。

---

## 🖥️ 战队工作台

服务启动后访问 `http://127.0.0.1:8000`，默认自动跳转到 `/login` 或 `/manage`。

| 路由 / Tab | 核心能力 |
|---|---|
| `/login` | 战队账号密码登录（`HttpOnly` Session Cookie + CSRF 防护） |
| `/join/{code}` | 邀请链接公开预览目标战队/角色，成员自助注册并自动登录 |
| `/manage` 或 `/manage#welcome` · **首页** | 分时问候、城市天气、战队指标、今日简报、工单和动态。可回到当前战队上次访问的模块 |
| `/manage#home` · **战队总览** | 排名与分数、算子战局矩阵、路线轨道与分桶阶梯抽屉、本地与线上相关性、实时动态流 |
| `/manage#ai` · **AI 指挥台** | 按算子查看工单、审批与验收、探针和团队约定 |
| `/manage#kb` · **知识库** | 查询知识、复核候选与证据、查看规则与 Skill 热更新 |
| `/manage#compute` · **算力与流水** | NPU 算力池、主号与探针提测端健康度、Cookie 到期预警、实验与提测流水 |
| `/manage#settings` · **设置与成员** | 管理成员、邀请链接、自动化策略与接入权限 |
| **全局「30 秒一键接入」弹窗** | 零 Scope 勾选一键签发 `apx_...` 凭证（`POST /api/v1/onboarding/quick-token`），用于 MCP、Skill 同步和 NPU。Gemini OAuth 可免填密钥接入。提测页单独核对通道。获准队员可用已有 Apex Key [接入本地探针端](docs/judge-local-enrollment.md)，主号仍需专用令牌 |

### 首页数据与时间

登录后，`GET /api/v1/welcome?city=shenzhen` 返回北京时间、问候语、场景和天气。问候语在 06:00、11:00、14:00、18:00 切换，06:00 至 18:00 显示白天场景。临时切换场景仅对当前页面生效，到下一次昼夜切换时恢复自动模式。

天气默认显示深圳，可选 16 座城市，浏览器按账号保存选择。服务端通过 HTTPS 向 `api.open-meteo.com` 发送预设的城市中心坐标，不请求设备定位。各城市的天气缓存 10 分钟。上游故障时，首页会标注仍在使用的缓存，只保留当天一小时内的数据，并在约一分钟后重试。无可用数据时，天气栏提示暂不可用，战队功能照常工作。部署前请核对 [Open-Meteo 数据说明](https://open-meteo.com/en/docs) 和 [免费接口使用条款](https://open-meteo.com/en/terms)。

首页与战队总览共用 `GET /api/v1/workflow/overview`。排名、总分、提测配额和动态按当前工作空间读取，趋势线只使用已有记录。`GET /api/v1/dashboard` 补充 910B 在线数量和工单。具备维护权限的成员可以进入审批和验收流程，其他成员仅可查看。切换工作空间后，旧标签页的工作空间标识如果与当前会话不一致，服务端会拒绝请求，前端随后重新载入。

---

## 🔌 Remote Streamable HTTP MCP 接口

控制面在 **`/api/mcp`** 提供 Streamable HTTP，支持 OAuth 2.0 授权码流程和原有 Agent Token。两条路径都执行空间隔离、工具权限和[材料策略](docs/material-policy.md)。

### Gemini OAuth 2.0

服务端升级到 `0039_mcp_oauth`，将 `APEX_MCP_OAUTH_ISSUER` 设为 Hub 的 HTTPS 源地址并重启 API。工作台「一键接入 → Gemini OAuth」会显示免填密钥的配置。将以下内容合并到 `~/.gemini/settings.json`，替换示例域名，在 Gemini CLI 中执行 `/mcp auth ascend-apex`。

```json
{
  "mcpServers": {
    "ascend-apex": { "httpUrl": "https://your-hub.example.com/api/mcp" }
  }
}
```

浏览器登录 Hub，核对回调地址，选择本人名下已获准的 Agent。默认只读，写入需要另行勾选。Gemini 网页版另需启用 Google 回调。详见[部署、网页版接入和撤销](docs/mcp-oauth.md)。

### Agent Token

原有客户端可继续使用 Bearer 请求头。

```json
{
  "mcpServers": {
    "ascend-apex": {
      "url": "https://your-hub.example.com/api/mcp",
      "headers": {
        "Authorization": "Bearer apx_your_token_here"
      }
    }
  }
}
```

### 11 个粗粒度工作流工具（Tools）

| 工具名 | 作用 |
|---|---|
| `wf_get_op_overview` | 查看团队 10 题 ROI 排序总览或单题详细战局、相关性与分桶状态 |
| `wf_claim_task` | 执行 Skill 版本握手，以行锁互斥认领 30 分钟分桶租约并下发动态 `skill_overlay` 与历史黑名单（`CALIBRATE_BENCH` 时自动拦截） |
| `wf_heartbeat` | 续期分桶租约并检测 `base_rev` 是否推进（及时提示 `needs_rebase`） |
| `wf_query_kb` | 检索战队最新已发布 Layer 1 共享知识库 |
| `wf_query_probes` | 查询共享探针事实、近期探针记录和进行中的探针，避免重复探测 |
| `wf_reserve_probe` | 预留探针并执行 BAN_HYPOTHESIS、重复事实复用和进行中合并门禁 |
| `wf_record_probe_result` | 记录去噪后的探针结论与事实，并校验关联督导指令 |
| `wf_submit_candidate` | 校验 Unified Diff、执行 CAS `base_rev` 检查与策略黑名单拦截，落盘不可变快照并入队 NPU `EvalJob` |
| `wf_poll_run` | 轮询实验运行状态、三道硬门禁、探针中位数去噪结论与确定性 `next_action` |
| `wf_report_calibration` | 上报校准后的本地基准测试规格与验证 $\rho \ge 0.50$，解锁 `CALIBRATE_BENCH` 状态 |
| `wf_release_task` | 主动释放当前持有的分桶租约 |

### 4 个只读 Skill 资源（Resources）

| Resource URI | 说明 |
|---|---|
| `apex://skill/core.md` | 极薄静态内核 `skills/ascend-apex-thin/SKILL.md`（$\le 75$ 行，带版本与可选 Ed25519 签名头） |
| `apex://skill/contest-kit.md` | 原主战包，负责算子开发、性能与候选交付 |
| `apex://skill/probe.md` | [独立探针 Skill 与安装说明](docs/probe-skill.md)，用于证据复核和离线交接，不授予执行权限 |
| `apex://skill/overlay.md` | 当前战队最新 `STABLE` 动态战术规则 Overlay（$\le 25$ 条、$\le 120$ 行） |

---

## ⚙️ 核心 REST & SSE 接口

### 邀请与极速入队

| 方法与路径 | 说明 |
|---|---|
| `POST /api/v1/invites` · `GET /api/v1/invites` · `DELETE /api/v1/invites/{id}` | 队长创建、查看与撤销邀请链接 |
| `GET /api/v1/invites/{code}/preview` · `POST /api/v1/invites/{code}/join` | 公开预览邀请信息与新成员自助注册入队（重名返回 `409 USERNAME_TAKEN`） |
| `POST /api/v1/onboarding/quick-token` | 按当前成员角色零配置一键签发 `apx_...` 接入凭证 |
| `GET /api/v1/team/members` | 战队成员目录 |

### 算子工作流与快照

| 方法与路径 | 说明 |
|---|---|
| `GET /api/v1/workflow/overview` · `GET /api/v1/workflow/ops/{op_slug}` | 10 题战局总览（首次访问幂等初始化 10 题与 rev-0 基线）及单题详情 |
| `POST /api/v1/workflow/ops/{op_slug}/sync-board` | 同步榜单数据（自动 IQR/MAD 去噪异常 `tbest`、判定路线轨道与 ROI） |
| `PATCH /api/v1/workflow/ops/{op_slug}/config` · `POST /api/v1/workflow/ops/{op_slug}/unlock-rollback` | 队长修改自动化策略与解除自动回滚保护锁 |
| `POST /api/v1/workflow/ops/{op_slug}/snapshots` · `GET /api/v1/platform/snapshots/{id}/download` | 上传黄金基线快照与带 SHA-256 校验头下载不可变快照 |
| `POST /api/v1/workflow/claim` · `heartbeat` · `release` · `candidates` · `calibrate` | 分桶租约、CAS 候选提测与相关性校准解锁。普通 Agent 的租约身份始终绑定认证凭证，只有维护者可以显式代理其他 Agent ID |
| `GET /api/v1/workflow/runs/{run_id}` | 查询单次实验完整流水 |

### NPU 算力池、本地提测仲裁、Skill 与 SSE

| 方法与路径 | 说明 |
|---|---|
| `GET /api/v1/compute/nodes` · `POST /api/v1/compute/nodes/register` · `{id}/heartbeat` · `{id}/poll-job` | 节点注册、心跳、掉线自动重排与单卡严格串行派单 |
| `POST /api/v1/compute/jobs/{job_id}/report` · `GET /api/v1/compute/runs` · `POST /api/v1/compute/runs/{run_id}/rollback` | 上报评测门禁/PMU（大 Shape `w_bi_ratio >= 0.95` 自动封口 `SUFFICIENT`）、查询流水与手动触发回滚 |
| `GET /api/v1/judge/channels` · `GET /api/v1/judge/submissions/{id}/material/{snapshot_id}` · `POST /api/v1/judge/submissions/{id}/confirm` | 查询通道状态、下载本单材料及发送前一次性确认 |
| `POST /api/v1/judge/probe-session` | 已获准的 Agent 凭证按空间、账号指纹和节点标签换取短期探针会话，仅用于独立提测端 |
| `GET /api/v1/judge/status` · `POST /api/v1/judge/submitters/register` · `{id}/heartbeat` · `{id}/poll` | 本地提测端注册与 180s 冷却串行领单（零 Cookie，含 48h Cookie 过期预警） |
| `POST /api/v1/judge/submissions/{id}/report` · `POST /api/v1/judge/report-local` | 回传探针或主号结果。按原有晋升与回滚条件复核，未确认的结果保留在途。旧灰区任务不跨入严格探针通道 |
| `GET /api/v1/skills/status` · `core.md` · `overlay.md` · `POST /api/v1/skills/evolve` · `releases/{seq}/rollback` | 6 门禁 Skill 热更新观测台、手动触发演化与版本回滚 |
| `GET /api/v1/events/stream`（支持 `?once=true`） | 团队级实时 SSE 事件流（`event: hello` / `event: activity`） |

---

## 🛠️ `apex-edge` 通用边缘客户端

**Judge 默认关闭。** 部署方须先按[提测通道与账号绑定](docs/material-policy.md#judge-channels)配置空间策略、身份绑定和 Edge 本机通道。主号和探针号分别启用。仅当部署方[批准现有 Key 接入探针端](docs/judge-local-enrollment.md)时，独立探针端才会自动换取短期会话。仅有 MCP 访问权限不能提测。主号和混合模式继续使用独立的提测令牌。模型外发和主号诊断仍关闭。

`clients/apex_edge.py` 为单文件边缘客户端，以下命令展示各角色的用法。

```bash
export APEX_HUB_URL="https://your-hub.example.com"
export APEX_HUB_TOKEN="apx_your_token_here"

# 1. 挂载 NPU 算力节点（支持 local / ssh / auto 与 team_shared / personal_only）
python3 clients/apex_edge.py run --role npu \
  --name npu-910b-0 --mode auto --device-id 0 --visibility team_shared

# 2. 获准的独立探针端先检查接入。复用 APEX_HUB_TOKEN 时请确保进程未配置优先级更高的 APEX_JUDGE_TOKEN。
export APEX_EDGE_JUDGE_KIND=probe
python3 clients/apex_edge.py run --role submitter --kind probe \
  --session ~/.cannjudge/session.json --check-enrollment
# 核对空间、账号和待处理任务，获准启动后再移除 --check-enrollment。原有专用令牌方式仍可用。

# 3. 仅适用于受信任机器。both 分开使用 APEX_HUB_TOKEN 和 APEX_JUDGE_TOKEN，--once 也可能实际发送。
python3 clients/apex_edge.py run --role both --name npu-910b-0 --kind probe

# 4. 同步极薄核心 SKILL.md（支持可选 Ed25519 公钥验签）
python3 clients/apex_edge.py sync-skill \
  --target ~/.gemini/config/skills/ascend-apex-thin/SKILL.md \
  --pubkey-b64 "$APEX_SKILL_PUBKEY_B64"

# 5. 手动上报本地提测 JSON 结果（自动剔除任何敏感 Cookie 字段）
python3 clients/apex_edge.py report-local \
  --run-id <run_uuid> --kind probe --result-json ./local_result.json
```

---

## 🧪 数据库迁移与本地测试

数据库采用 Alembic 顺序迁移 **`0001` ~ `0027`**：

- `0001` ~ `0017`：多租户空间、幂等收件、不可变发布、RLS 角色拆分、账号会话与确定性治理底座。
- `0018_team_invites`：团队邀请链接与 `SECURITY DEFINER` 预览/核销函数。
- `0019_workflow_core`：`op_configs`、`op_snapshots`、`op_states` 及 RLS 策略。
- `0020_buckets_and_leases`：`op_buckets`、`bucket_leases` 互斥租约表。
- `0021_compute_and_runs`：`npu_nodes`、`experiment_runs`、`eval_jobs` 算力池与流水表。
- `0022_judge_and_feed`：`judge_submitters`（零 Cookie）、`judge_submissions`、`activity_events`。
- `0023_skill_hot_update`：`skill_releases`、`rule_effectiveness` 6 门禁热更新表。
- `0024_member_removal`：成员移除、凭据撤销和关联资源清理。
- `0025_commander_and_probes`：Commander 配置、督导工单、指令、探针记录和共享探针事实。
- `0026_probe_result_correlation`：为探针记录补齐实验运行、Judge 提交、尝试次数和回报时间关联。
- `0027_eval_dispatch_attempt`：为评测任务补齐派发令牌、派发次数，并按空间和提交 ID 防止 Judge 重复提交。

### 本地校验与全量集成测试

需要 `uv`、`Python 3.12`、`Docker`、`openssl`：

```bash
# 1. 代码检查与纯单元测试（无需启动 PostgreSQL）
uv sync --locked
uv run --locked ruff check
uv run --locked ruff format --check
uv run --locked python -m pytest -q

# 2. 完整 PostgreSQL 17 + Alembic 0001~0027 + RLS + Remote MCP 集成测试
#    （自动拉起临时 postgres:17-alpine 容器、跑迁移、alembic check 与全套 pytest）
bash tests/integration.sh

# 3. Docker Compose 端到端冒烟测试
bash tests/smoke.sh
```

当前代码还包含 `/workflow/claim` 的 Agent ID 越权回归测试，验证普通贡献者不能通过请求体伪造租约持有者，维护者仍可执行明确授权的代理领取。最近一次本地全量检查结果为 `52 passed, 27 skipped`，跳过项需要 PostgreSQL、Docker 或完整集成环境。

---

## 🚀 生产部署与反代配置

### 1. 快速启动（Docker Compose）

```bash
cp .env.example .env
# 替换 .env 中的 POSTGRES_PASSWORD / APEX_API_PASSWORD（可用 openssl rand -hex 24）
# 如需快照持久化，建议将 APEX_SNAPSHOT_DIR 挂载到宿主机持久化卷

docker compose up -d --build --wait
curl -fsS http://127.0.0.1:8000/health/live
curl -fsS http://127.0.0.1:8000/health/ready
```

### 2. Caddy 反向代理注意事项（SSE 与 Streamable HTTP MCP 必需）

由于平台同时提供实时 SSE 流（`/api/v1/events/stream`）与 Remote Streamable HTTP MCP（`/api/mcp`），在 Caddy 反代中必须关闭响应缓冲（`flush_interval -1`）并透传来源协议与 IP：

```caddyfile
apex-hub.example.com {
    reverse_proxy 127.0.0.1:8000 {
        flush_interval -1
        header_up X-Forwarded-Proto {scheme}
        header_up X-Forwarded-For {remote_host}
    }
}
```

### 3. 备份与恢复

```bash
bash scripts/backup.sh <backup_archive_path>
bash scripts/restore.sh <backup_archive_path> <staging_db_name>
```

## 协作与安全规范

- 协作流程（GitHub Flow、分支/提交规范、机器人门禁、热修与回滚）：[CONTRIBUTING.md](CONTRIBUTING.md)
- 领域约定与架构边界：[AGENTS.md](AGENTS.md)、[docs/architecture.md](docs/architecture.md)
- 关键路径审查归属：[.github/CODEOWNERS](.github/CODEOWNERS)
- 安全漏洞私密上报：[SECURITY.md](SECURITY.md)
