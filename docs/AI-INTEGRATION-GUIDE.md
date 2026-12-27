# Ascend Apex Hub · AI Agent 全流程接入指南

> **读者定位**：本文档面向 **AI Coding Agent（Claude Code / Cursor / Codex / Antigravity / OpenCode / 自研 Agent）** 以及自动化脚本编写者。所有路径、环境变量、HTTP 方法、JSON Schema 与错误恢复策略均与当前服务端代码严格对齐，可直接按步骤执行。

---

## 0. AI 快速决策表（TL;DR）

在执行任何操作前，先确认你的运行环境并选择**唯一一条**主接入链路：

| 你的运行场景 | 推荐接入方式 | 必需环境变量 | 核心入口 |
|---|---|---|---|
| **日常昇腾算子开发（已装 `Ascend-Apex-Skill`）** | **方式 A：Skill 内置集成** | `APEX_HUB_URL`, `APEX_HUB_TOKEN` | `kb_manager.py sync-hub` / `query-dir --use-hub` |
| **Gemini CLI / 网页版自定义应用** | [远程 MCP OAuth 2.0](mcp-oauth.md) | 客户端无需 Agent 密钥 | `https://hub.example.com/api/mcp` |
| **IDE / CLI 支持 MCP 协议** | **方式 B：MCP stdio 桥接** | `APEX_HUB_URL`, `APEX_HUB_TOKEN` | `uv run --locked python -m app.mcp_bridge`（15 个工具） |
| **NPU 隔离容器 / 弱网断网 / 无第三方依赖脚本** | **方式 C1：独立 `skill_bridge` CLI** | `APEX_HUB_URL`, `APEX_HUB_TOKEN`（验签另配公钥） | `python3 -m clients.skill_bridge`（仅需标准库） |
| **自定义 Agent / CI 流水线直接调接口** | **方式 C2：直连 HTTPS REST API** | `APEX_HUB_URL`, `APEX_HUB_TOKEN` | `Authorization: Bearer apx_...` + `/api/v1/*` |

### 使用 Agent Token 的接入前提

1. **`APEX_HUB_URL`**：必须为 **`https://<your-hub-domain>`**（仅本地调试允许回环 `http://127.0.0.1:<port>` 或 `http://localhost:<port>`；非回环明文 HTTP、带查询参数或重定向都会被客户端拒绝）。
2. **`APEX_HUB_TOKEN`**：以 `apx_` 开头、长度 40–128 的 ASCII Bearer Token，**严禁硬编码到代码仓库、日志或公开文档中**。
3. **禁止绕过校验**：服务端所有写接口启用 `extra="forbid"` 与 `allow_inf_nan=False`，**严禁多传未定义字段或 `NaN`/`Infinity`**。

---

## 1. 获取凭据与权限映射（Step 0）

### 1.1 自助签发 API Token（推荐，无需运维介入）

1. 团队成员打开 Web 门户 `https://<your-hub-domain>/login`，使用管理员分配的账号密码登录。
2. 进入 `https://<your-hub-domain>/manage#members`，点击 **「+ 签发我的 API Token」**（维护者也可点击 **「+ 签发团队 API Token」**）。
3. 选择最小必要权限与有效期（1–30 天），复制一次性展示的明文 `apx_...`。

### 1.2 管理员 CLI 签发（服务端容器内）

```bash
# 1. 创建私有空间与团队（仅首次）
docker compose run --rm --no-deps migrate \
  python -m app.admin create-space <space_slug> <team_slug>

# 2. 签发绑定空间与团队的 Agent Token
docker compose run --rm --no-deps migrate \
  python -m app.admin issue-token <space_uuid> <team_uuid> \
  --scope knowledge:read \
  --scope proposals:write \
  --scope evidence:write \
  --days 30 --label "agent-910b-node1"
```

### 1.3 角色与 Scope 权限矩阵

> 空间（`space_id`）与团队（`team_id`）由服务端根据 Token 摘要自动绑定并写入 PostgreSQL 事务级 RLS，客户端**无需也不应**在请求头中伪造租户 ID。

| Scope | 允许的接口 / 能力 | `reader` | `contributor` | `maintainer` |
|---|---|:---:|:---:|:---:|
| `knowledge:read` | `/status`、`/flow`、`/activity`、`/releases/*`、`/search`、`/knowledge/*`、`/families`（读）、`/invalidations`、`/proposals`（读） | ✅ | ✅ | ✅ |
| `proposals:write` | `POST /proposals`、`/distillation-batches`、`/conflicts`、`/promotion-requests`、`/families` | ❌ | ✅ | ✅ |
| `evidence:write` | `POST /evidence` | ❌ | ✅ | ✅ |
| `verification:claim` | `GET /verification-tasks`、`POST /verification-tasks/{id}/claim` & `/results` | ❌ | ✅ | ✅ |
| `maintainer:write` | `/maintainer/*`、`/accounts`（成员管理、核验证据、批准算子族、撤销、回滚） | ❌ | ❌ | ✅ |

---

## 2. 环境变量配置与连通性自检（Step 1）

在终端或容器环境中注入变量（以下均为示例占位符）：

```bash
export APEX_HUB_URL="https://hub.example.com"
export APEX_HUB_TOKEN="apx_replace_with_your_real_token"
```

执行**两步自检**（AI Agent 每次新会话或切机器时优先执行）：

```bash
# 1. 服务存活与数据库就绪（无需鉴权；返回 503 表示后端数据库暂不可用）
curl -fsS "${APEX_HUB_URL}/health/ready"

# 2. 验证 Token 有效性并获取当前空间、最新 Release 序号与撤销 Epoch
curl -fsS -H "Authorization: Bearer ${APEX_HUB_TOKEN}" \
  "${APEX_HUB_URL}/api/v1/status"
```

预期 `/api/v1/status` 关键返回字段：

```json
{
  "space_id": "11111111-1111-4111-8111-111111111111",
  "space_slug": "demo-space",
  "team_id": "22222222-2222-4222-8222-222222222222",
  "team_slug": "demo-team",
  "head_seq": 5,
  "invalidation_epoch": 0,
  "can_maintain": false,
  "queue": {"pending": 0, "running": 0, "completed": 3, "dead": 0}
}
```

- 记录 `head_seq`（后续所有检索均绑定到固定 Release 序号，避免同轮次内知识漂移）。
- 记录 `invalidation_epoch`（若该值增大，说明有旧规则被撤销，需触发重新检索/审查）。

---

## 3. 接入方式详解（三选一或组合）

### 方式 A：搭配 `Ascend-Apex-Skill`（算子开发默认推荐）

前置：已安装配套仓库 `Ascend-Apex-Skill`（`<skill_root>` 通常为 `~/.gemini/config/skills/ascend-apex` 或本地克隆路径）。

```bash
# 1. 同步云端最新签名 QUICKREF.md 快照并校验 SHA-256 与 Token 状态
python3 <skill_root>/scripts/kb/kb_manager.py sync-hub --op-dir <op-dir>

# 2. 开工 O(1) 方向查询 + 云端 10 维检索 + 防线 4 撤销校验
python3 <skill_root>/scripts/kb/kb_manager.py query-dir \
  --op-dir <op-dir> --use-hub --params T=32,C=64

# 3. 遇到错误码或 msprof 异常症状时一键反查云端与本地规则
python3 <skill_root>/scripts/kb/kb_manager.py query-dir --error 507035 --use-hub
```

---

### 方式 B：MCP stdio 接入（通用 AI IDE / Agent）

任意支持 MCP stdio 的客户端（Claude Desktop / Claude Code / Cursor / Antigravity 等）只需在 MCP 配置中加入：

```json
{
  "mcpServers": {
    "ascend-apex-hub": {
      "command": "uv",
      "args": [
        "run",
        "--directory",
        "/abs/path/to/Ascend-Apex-Hub",
        "--locked",
        "python",
        "-m",
        "app.mcp_bridge"
      ],
      "env": {
        "APEX_HUB_URL": "https://hub.example.com",
        "APEX_HUB_TOKEN": "apx_replace_with_your_real_token"
      }
    }
  }
}
```

> **注意**：`app/mcp_bridge.py` 内部显式禁用系统 HTTP 代理（`ProxyHandler({})`）与重定向（`NoRedirect`），直连 `APEX_HUB_URL`；单次响应上限 2 MiB、超时 10 秒。

#### MCP 全部 15 个工具速查

| 阶段 | 工具名 | 所需 Scope | 核心用途 |
|---|---|---|---|
| **探针与版本** | `kb_status` | `knowledge:read` | 读取空间、最新 `head_seq`、`invalidation_epoch`、队列计数 |
| | `kb_get_release` | `knowledge:read` | 获取最新或指定序号的 Release 清单（`release=None` 取最新） |
| **知识检索** | `kb_search` | `knowledge:read` | 在固定 `release` 中按关键词 + 10 维上下文 + `params`/`error_codes` 检索 |
| | `kb_get` | `knowledge:read` | 读取指定 `entry_id` 在某 `release` 中的完整内容 |
| | `kb_list_families` | `knowledge:read` | 列出固定 `release` 冻结的算子族与模板元数据 |
| **证据与回流** | `kb_add_evidence` | `evidence:write` | 提交单条实测证据摘要，返回 `evidence_id` |
| | `kb_propose` | `proposals:write` | 提交单条知识候选 / 修订（带幂等键） |
| | `kb_submit_batch` | `proposals:write` | 原子提交四问蒸馏批次（`Q1`–`Q4` + 0..25 条候选） |
| | `kb_proposal_status` | `knowledge:read` | 查询已提交候选的当前治理状态与 `reason_code` |
| | `kb_report_conflict` | `proposals:write` | 对已发布某版本条目申报冲突 |
| | `kb_request_promotion` | `proposals:write` | 携带复验证据申请条目晋升（如 `L1 → L2`） |
| | `kb_register_family` | `proposals:write` | 提交新算子族与模板等待维护者审批 |
| **独立复验** | `kb_get_verification_tasks` | `verification:claim` | 按本地硬件环境画像拉取匹配的待复验任务 |
| | `kb_claim_verification` | `verification:claim` | 领取有界租约并获取 `lease_token` 与 `lease_until` |
| | `kb_submit_verification` | `verification:claim` | 回传复验结论（`passed`/`failed`/`insufficient_signal`）与新证据 ID |

---

### 方式 C1：独立 `clients/skill_bridge` CLI（离线 Outbox / 签名验签）

核心传输与 SQLite Outbox **零第三方依赖**（仅标准库）；如需验证 Ed25519 快照签名，需安装 `cryptography`（或在 Hub 仓库内使用 `uv run --locked`）。

```bash
export APEX_HOME="${HOME}/.ascend-apex"
export APEX_HUB_PROFILE="default"          # 多团队可用不同 profile 隔离本地缓存与 outbox
export APEX_HUB_URL="https://hub.example.com"
export APEX_HUB_TOKEN="apx_replace_with_your_real_token"

# 如启用签名快照同步，额外配置服务端 Ed25519 公钥路径与 key_id：
# export APEX_RELEASE_PUBLIC_KEY="/path/to/hub_release_pub.pem"
# export APEX_RELEASE_KEY_ID="prod-2026-01"

# 1. 检查连通性与本地 outbox 计数（首次运行自动绑定 profile 到该 space/team）
python3 -m clients.skill_bridge hub-status

# 2. 离线落盘四问蒸馏批次到 SQLite Outbox（支持文件路径或 "-" 标准输入）
python3 -m clients.skill_bridge distill batch.json

# 3. 联网补发 Outbox（收到 server_received 才标记 acked；临时失败自动指数退避）
python3 -m clients.skill_bridge flush-outbox --limit 100

# 4. 查询本地回执与远端治理状态
python3 -m clients.skill_bridge outbox-receipt <idempotency_key>
python3 -m clients.skill_bridge proposal-status <proposal_uuid>

# 5. 下载并校验签名发布快照，随后按工作区与轮次固定版本
python3 -m clients.skill_bridge sync
python3 -m clients.skill_bridge pin-round <workspace_uuid> <round_id>
# 断网回退缓存：pin-round <workspace_uuid> <round_id> --offline
```

---

### 方式 C2：直连 HTTPS REST API（全流程标准协议）

以下全部示例使用合成数据，且**严格符合服务端 Pydantic `extra="forbid"` 强校验**。

#### Step 2：固定版本检索知识 + 检查撤销事件（开工前必做）

```bash
# 2.1 在固定 Release 中执行 10 维检索（注意：必须是 POST，不是 GET）
curl -fsS -X POST "${APEX_HUB_URL}/api/v1/search" \
  -H "Authorization: Bearer ${APEX_HUB_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{
    "release": 5,
    "query": "UB sentinel MTE scalar sync",
    "context": {
      "soc": "Ascend910B",
      "arch": "dav_c220",
      "cann": "9.1.0",
      "operator": "ExampleOp",
      "dtype": "float32",
      "params": {"T": 32, "C": 64},
      "error_codes": [],
      "purpose": "optimize"
    },
    "limit": 20,
    "cursor": 0
  }'

# 2.2 拉取自本地上次同步 epoch 之后的撤销事件（防线 4）
curl -fsS -H "Authorization: Bearer ${APEX_HUB_TOKEN}" \
  "${APEX_HUB_URL}/api/v1/invalidations?after_epoch=0&limit=100"

# 2.3 按需下载固定版本的渲染文件（如 quickref / manifest 中的任意 file_id）
curl -fsS -H "Authorization: Bearer ${APEX_HUB_TOKEN}" \
  "${APEX_HUB_URL}/api/v1/releases/5/manifest"
curl -fsS -H "Authorization: Bearer ${APEX_HUB_TOKEN}" \
  "${APEX_HUB_URL}/api/v1/releases/5/files/quickref"
```

#### Step 3：先提交实测证据，再回流知识候选 / 四问批次

> **顺序约束**：写候选时若要关联实测证据，**必须先调 `POST /api/v1/evidence`** 拿到服务端返回的 `evidence_id`，再将该 UUID 填入 `evidence_ids` / `evidence_refs`。

**3.1 提交实测证据（`POST /api/v1/evidence`）**

```bash
curl -fsS -X POST "${APEX_HUB_URL}/api/v1/evidence" \
  -H "Authorization: Bearer ${APEX_HUB_TOKEN}" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: ev:demo-op:r01:exp-01" \
  -d '{
    "schema_version": 2,
    "idempotency_key": "ev:demo-op:r01:exp-01",
    "workspace_id": "33333333-3333-4333-8333-333333333333",
    "round_id": "round-01",
    "experiment_id": "exp-01",
    "problem_id": "demo-problem-001",
    "operator": "ExampleOp",
    "source_type": "direct_measurement",
    "artifact_sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
    "soc": "Ascend910B",
    "arch": "dav_c220",
    "cann": "9.1.0",
    "dtype": "float32",
    "correctness_result": "passed",
    "opp_path_verified": true,
    "profiling_protocol": "msprof_op_summary_v1",
    "warm": true,
    "first3": false,
    "repetition_count": 10,
    "measurement_unit": "us",
    "baseline_metrics": {"duration_us": 120.5},
    "candidate_metrics": {"duration_us": 78.2}
  }'
```

成功返回 `201`（重放返回 `200` 且 `"replayed": true`）：

```json
{"evidence_id": "44444444-4444-4444-8444-444444444444", "status": "server_received", "replayed": false}
```

**3.2 原子提交四问蒸馏批次（`POST /api/v1/distillation-batches`，推荐）**

> 也可单独提交候选到 `POST /api/v1/proposals`（请求体为下例 `proposals[0]`）。注意：批次内所有 `proposals` 的 `workspace_id`、`round_id` 必须与外层一致，且 `idempotency_key` 互不相同。

```bash
curl -fsS -X POST "${APEX_HUB_URL}/api/v1/distillation-batches" \
  -H "Authorization: Bearer ${APEX_HUB_TOKEN}" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: batch:demo-op:r01" \
  -d '{
    "schema_version": 2,
    "idempotency_key": "batch:demo-op:r01",
    "workspace_id": "33333333-3333-4333-8333-333333333333",
    "round_id": "round-01",
    "four_questions": {
      "Q1": {"status": "found", "reason": "在 910B 上用显式同步替换全流水屏障后消除卡顿"},
      "Q2": {"status": "no_new", "reason": "本轮无新硬件坑位"},
      "Q3": {"status": "no_new", "reason": "本轮无新负面黑名单条目"},
      "Q4": {"status": "not_applicable", "reason": "无跨算子族共性模板变更"}
    },
    "evidence_refs": ["44444444-4444-4444-8444-444444444444"],
    "proposals": [
      {
        "schema_version": 2,
        "idempotency_key": "prop:demo-op:r01:p01",
        "workspace_id": "33333333-3333-4333-8333-333333333333",
        "round_id": "round-01",
        "operation": "propose_claim",
        "category": "hardware_law",
        "claim": {
          "subject": "mte_scalar_sync",
          "predicate": "explicit_event_sync",
          "effect": "improvement",
          "metric": "duration_us",
          "direction": "lower_is_better",
          "statement": "在 Ascend 910B 上对 MTE 与 Scalar 间依赖使用显式 SetFlag/WaitFlag 可避免未同步数据竞争并降低等待耗时"
        },
        "scope": {
          "soc": "Ascend910B",
          "arch": "dav_c220",
          "cann": "9.1.0",
          "operator": "ExampleOp",
          "dtype": "float32"
        },
        "boundary": "适用于需要跨 MTE2/S 或 S/V 交换标量索引的自定义 Ascend C kernel",
        "evidence_ids": ["44444444-4444-4444-8444-444444444444"],
        "requested_grade": "L1",
        "visibility_request": "private"
      }
    ]
  }'
```

**3.3 修订 / 申报冲突 / 晋升申请的必填字段**

当 `operation` 为 `revise_claim`、`report_conflict`（端点 `POST /api/v1/conflicts`）或 `request_promotion`（端点 `POST /api/v1/promotion-requests`）时，**必须同时提供**以下 3 个字段：
- `base_release`：正整数，当前基准发布序号
- `target_id`：UUID，目标知识条目 ID
- `expected_revision`：正整数，目标条目的当前修订号

#### Step 4：追踪候选治理状态与参与独立复验

```bash
# 4.1 查单条候选状态
curl -fsS -H "Authorization: Bearer ${APEX_HUB_TOKEN}" \
  "${APEX_HUB_URL}/api/v1/proposals/<proposal_uuid>"

# 4.2 查询匹配本机环境的待复验任务（需 verification:claim 权限）
curl -fsS -H "Authorization: Bearer ${APEX_HUB_TOKEN}" \
  "${APEX_HUB_URL}/api/v1/verification-tasks?soc=Ascend910B&arch=dav_c220&cann=9.1.0&operator=ExampleOp&dtype=float32&limit=10"

# 4.3 领取复验任务租约（返回 lease_token 与 lease_until）
curl -fsS -X POST "${APEX_HUB_URL}/api/v1/verification-tasks/<task_uuid>/claim" \
  -H "Authorization: Bearer ${APEX_HUB_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{
    "profile": {
      "soc": "Ascend910B",
      "arch": "dav_c220",
      "cann": "9.1.0",
      "operator": "ExampleOp",
      "dtype": "float32"
    },
    "resources_available": true,
    "available_seconds": 1800
  }'

# 4.4 本地实测并先上传新证据后，提交复验结果
curl -fsS -X POST "${APEX_HUB_URL}/api/v1/verification-tasks/<task_uuid>/results" \
  -H "Authorization: Bearer ${APEX_HUB_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{
    "lease_token": "55555555-5555-4555-8555-555555555555",
    "outcome": "passed",
    "summary": "在独立算子用例上复验通过，warm 中位耗时下降 22%",
    "evidence_ids": ["44444444-4444-4444-8444-444444444444"]
  }'
```

---

## 4. 状态机语义与 AI 必须遵守的红线

### 4.1 关键语义（不要误判）

- **`server_received` ≠ 已发布生效**：收件接口仅表示已持久化入库并进入治理队列；只有维护者核验证据且治理/发布流程生成新 `release_seq` 后，知识才会出现在对应版本的 `/search` 和 `QUICKREF.md` 中。
- **候选状态（`status`）**：
  - `pending` / `reviewing`：等待或正在治理处理
  - `needs_evidence`：缺适用域内已核验实测证据，或待独立跨题复验
  - `disputed`：与已有同适用域结论冲突，等待复验或维护者裁决
  - `accepted`：已纳入正式发布（`published_release` 非空）
  - `rejected`：被确定性规则拒绝
- **幂等键（`idempotency_key`）规范**：
  - 正则：`^[A-Za-z0-9._:/-]+$`，长度 1–160；如同时传 `Idempotency-Key` 请求头，**必须与 JSON 体内的 `idempotency_key` 完全一致**，否则 `422`。
  - 重试同一网络失败请求时**必须复用原幂等键和原内容**；修改内容后**必须换新幂等键**，否则服务端返回 `409`。
- **请求体大小上限**：所有 `POST/PUT/PATCH /api/v1/*` 限制为 **256 KiB**（超出返回 `413`）。原始日志、构建产物留在本地，只上传结构化摘要与 `artifact_sha256`（64 位小写十六进制）。

### 4.2 AI Agent 绝对禁止事项

1. **禁止**将 `APEX_HUB_TOKEN`、账号密码或服务端 `.env` 写入任何提交文件、日志回显或提示词持久化记录中。
2. **禁止**伪造 `artifact_sha256`、`correctness_result: "passed"` 或未实测的 `baseline_metrics` / `candidate_metrics`。
3. **禁止**在 JSON 请求体中添加未在 Schema 中声明的自定义字段（`extra="forbid"` 会直接 `422`）。
4. **禁止**在 `context.params` 中传入布尔值（`true`/`false`）或 `NaN`/`Infinity`（仅接受 `int | float | str`）。

---

## 5. 错误码自动恢复决策表

| HTTP 状态 | 常见 `code` | 原因 | AI Agent 应采取的动作 |
|---|---|---|---|
| `401` | `UNAUTHENTICATED` | Token 无效、已过期、已吊销或格式不符（非 `apx_`） | 停止重试，提示用户前往 `/manage#members` 重新签发 Token |
| `403` | `FORBIDDEN` / `NO_WORKSPACE_ASSIGNED` | Token 缺少该接口所需 Scope，或账号未绑定工作区 | 核对第 1.3 节 Scope 矩阵，勿反复重试 |
| `409` | 幂等冲突 / 租约冲突 | 同一 `idempotency_key` 提交了不同内容，或版本/租约已过期 | 检查是否修改了 payload（改内容需换新 key）；若为修订/冲突请求，先重新 `GET /api/v1/status` 刷新 `base_release` |
| `413` | `PAYLOAD_TOO_LARGE` | 请求体超过 256 KiB | 精简 `statement`/`boundary`/模板体积，切勿内嵌原始日志 |
| `422` | `SCHEMA_INVALID` | 缺少必填字段、存在多余字段、UUID/SHA-256 格式错或头体幂等键不一致 | 查看响应 `details[].location` 与 `details[].type` 精准修正字段后再发 |
| `503` | `SERVICE_UNAVAILABLE` | 数据库或服务端临时不可用（`retryable: true`） | 本地先落盘（`skill_bridge distill`）或指数退避重试，勿丢弃本轮蒸馏结果 |

---

## 6. 维护者闭环（治理、发布、撤销与回滚）

- **Web 管理门户（推荐）**：访问 `https://<your-hub-domain>/manage`，可在 **提案与流转**、**算子族**、**成员与凭据** 页直接完成证据核验、算子族审批、条目撤销、前进回滚及成员/Token 管理。
- **服务端 CLI**：

```bash
# 运行一次确定性治理（或启动常驻 worker）
docker compose run --rm --no-deps migrate python -m app.worker --once
docker compose --profile governance up -d

# 核验证据 / 审批算子族 / 显式发布新快照
docker compose run --rm --no-deps migrate python -m app.admin verify-evidence <evidence_uuid> --reason "..."
docker compose run --rm --no-deps migrate python -m app.admin approve-family <proposal_uuid> --reason "..."
docker compose run --rm --no-deps migrate python -m app.worker --once --publish

# 撤销问题条目并前进生成新快照（触发客户端防线 4）
docker compose run --rm --no-deps migrate python -m app.admin invalidate <space_uuid> <entry_uuid> <revision> --reason "..."
docker compose run --rm --no-deps migrate python -m app.admin rollback <space_uuid> <target_seq>
```
