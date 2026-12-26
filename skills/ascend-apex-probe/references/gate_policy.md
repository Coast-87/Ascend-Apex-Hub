# C01–C03 · AB 类探针门控与防源码泄露约束

本文件定义探针任务在**任何材料离开受控区之前**必须通过的确定性分类门控与跨端隔离规范，与 Hub 服务端 `probe_isolation.py`（L1–L5 双轨与相似度扫描）、`material_policy.py`（H10 读边界与外发锁零）及 `probe_gate.py`（AB 分类与 C03 审计台账）协同生效。

## 1. AB 类与 UNKNOWN 三态分类（C01）

严禁仅凭调用方或 AI 口头声明 `"B"` 类放行；必须按**展开后的最终完整制品**做确定性核验，且遵守**最高密级继承原则**（任一依赖或配对对象属 A 类，整体升为 A 类，不可自动降级）。

| 类别 | 确定性判定条件 | 路由与动作 |
|---|---|---|
| **B 类（纯探针范围类）** | **必须同时满足**：<br>1. `problem_type ∈ {P1, P2, P6}` 且 `probe_kind` 属白名单（`shape_bisect / hidden_score / node_noise / cold_scalar`）；<br>2. 血统严格基于 `probe_shell_rev`（非 `main`、非 `is_golden`、非 `best_snapshot_id`）；<br>3. 制品包含非符号链接 `.probe-shell-only` 标记；<br>4. 有效新增行 ≤ 上限（默认 120 行）且通过全量 `main` 快照相似度扫描（Winnowing `k=7` 包含度 < 0.35 且连续同构行 < 25）；<br>5. `paired_with_main_baseline = false`，无主力日志或可还原差分 | `ALLOW_PROBE_B`：仅可进入探针轨；当前 H10 外发关闭期 `external_budget = 0`，未来放开须逐轮授权 |
| **A 类（含源码/方向泄露风险）** | **命中任意一条即判 A**：<br>1. `problem_type ∈ {P4, P5}` 或 `probe_kind ∈ {ab_verify, custom}`；<br>2. 基于主力版 / 优化父版改写，或携带可还原主力父版的 `parent_rev` / `file_overrides` / patch；<br>3. 缺失 `.probe-shell-only`、补丁超行或命中主力代码相似度阈值；<br>4. 与我方真实优化基线做同批配对、同节点对照或自动重锚 | 目标为探针通道时直接 **`DENY`**（禁止自动切主号）；目标为主号诊断时走受控评审，核齐要件方得 **`ROUTE_MAIN_A`** |
| **UNKNOWN（依赖不明）** | 缺快照/基线血缘、物化失败、空制品、或主号诊断授权/覆榜/恢复预算缺项 | **`HOLD_UNKNOWN`**（等同 A 类阻断，列出缺项，绝不降级放行） |

**核心反例**：同一道二分查范围（P1 / `shape_bisect`）问题，基于 `probe_shell_rev` 独立最小模板写出判 **B 类**；为了跑得快不超时而基于我方优化父版修改的探针，仍判 **A 类**，严禁进入探针号通道。

## 2. A 类诊断走主号的受控硬门禁

基于主力版的 P4/P5 轻量可行性、敏感性验证或路径替换差分若需走主号诊断通道（`account_purpose = "main_diagnostic"`），必须同时满足以下 5 项硬条件，缺任一项均判 `HOLD_UNKNOWN`：

1. **人工显式确认**：`human_confirmed = true`，禁止由探针号失败后自动切换主号；
2. **有效期授权单**：具备明确的 `authorization_ref` 与未过期 `expires_at`；
3. **覆榜影响声明**：显式声明 `no_overwrite` 或 `overwrites_latest_with_recovery`（不得为 `unknown`）；
4. **诊断与恢复双预算**：`diagnostic_budget >= 1`；凡声明会覆盖 latest 榜行时，必须同时预留 `recovery_budget >= 1` 并绑定当前黄金基线的 `recovery_target_rev`；
5. **用途隔离**：强制标记 `isolate_from_promote_main = true` 与 `exclude_from_scoring_calibration = true`，诊断回执绝不混入正式晋升或普通预测校准。

## 3. 跨端旁路防护清单（C02）

- **Patch 展开校验**：始终对展开后的完整文件集合做相似度扫描与 `artifact_manifest_sha256` 摘要，不以 diff 行数少代替血缘检查。
- **派生作业继承**：灰区复测、配对基线、榜首跳变重锚与失败重试全部继承上游最高密级，不得降级转入探针号。
- **读边界协同（H10）**：探针信息号（`information`）在快照下载、REST/MCP、SSE 与模型工具上下文上保持只读公开摘要隔离，绝不与主号共享工作目录、缓存或会话凭据。
- **Edge 二次防呆**：`apex_edge.py` 派发 `kind="probe"` 前二次核验 `snapshot_track="probe_shell"`、`probe_gate_verified=true` 与非符号链接 `.probe-shell-only`。

## 4. 不可变离线审计单（C03）

每次门控预检（`POST /api/v1/probe-governance/gate/evaluate`）及 L5 派发终闸均写入不可变 `ProbeEvent(kind="gate_decision")`，仅由维护者通过 `GET /api/v1/probe-governance/gate/audits` 查询。审计单严禁包含密钥、Cookie 或源码正文，固定记录：
- `gate_decision`（`ALLOW_PROBE_B` / `ROUTE_MAIN_A` / `HOLD_UNKNOWN` / `DENY`）、`material_class`、`rules_triggered`、`missing_items`；
- `lineage_proof`（`track`、`parent_rev`、`probe_shell_rev`、`has_probe_marker`、`added_lines`、`containment`、`contiguous_shared_lines`、`artifact_manifest_sha256`）；
- `account_purpose`、`overwrite_impact`、`diagnostic_budget`、`recovery_budget`、`recovery_target_rev`、`authorization_ref`、`expires_at`、`external_budget`。
