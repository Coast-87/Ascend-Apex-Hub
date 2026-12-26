# H11–H12 Web 管理端、历史迁移与灰度回滚说明

本版保留 [H10 材料保护](material-policy.md)、[探针协议](probe-protocol.md)与[执行验收](probe-execution-review.md)。迁移、V2 外部执行和外部模型传输始终没有外发预算（`external_budget = 0`）。原有 Judge 通道默认关闭，部署方可[单独配置提测身份与通道](material-policy.md#judge-channels)。迁移不会更改这些开关。

## Web 管理端（H11）

- 主入口仍为 `/manage`（`app/web/index.html` 加载 `apex-v3.css?v=10` 与 `v3/main.js?v=10`），保留五个导航页与 `#commander` / `#team` 兼容地址，无新增前端构建链。
- 拆分 `probe-tasks.js`、`probe-review.js`、`research.js`、`scoring.js`、`probe-policy.js` 五个原生 ES 模块；计分、预算、权限与策略判定全部来自服务端。
- **D04 旧表单修复**：`POST /api/v1/probes/reserve` 按 `PROCEED` / `RESERVED` / `DUPLICATE_REUSED` / `IN_FLIGHT_WAIT` / `SOFT_PROBE_CAP_REACHED` 显式分支。命中历史或等待在途时只读展示且保留表单草稿，严禁取 `existing_record.id` 回填；回填必须校验服务端返回的目标 ID、算子与终态。
- **D05/D06**：探针事实置顶仅影响展示排序，不提升证据等级；旧 `commander.js` 中冲突文案与直接完成写口已退役。
- **工作区切换**：切换空间时立即递增 `workspaceEpoch` 并清空视图缓存，拦截迟到响应；刷新失败不伪装成零条记录。

## 历史数据兼容与分批迁移（H12）

迁移保留原始 `ProbeRecord`、`ProbeFact`、`JudgeSubmission`、`CommandCenterTask` 与 `ExperimentRun` 不变，仅追加写入有来源指纹的 `ResearchEntry` 与 `ProbeEvent` 映射。严禁补造缺失的 `platform`、`competition_id` 或 `problem_id`。

| 步骤 | 接口（仅维护者） | 约束与验收 |
|---|---|---|
| M1 盘点 | `GET /api/v1/probe-governance/migration/inventory` | 统计原件、在途、作废、孤立/跨题引用、模板差异及身份就绪度，生成 `inventory_digest` |
| M2 预演 | `POST /api/v1/probe-governance/migration/run` (`dry_run=true`) | 零业务写入、零预约、零外发；返回待导、重复、冲突、缺身份隔离与 `preview_digest` |
| M3 导入 | `POST /api/v1/probe-governance/migration/run` (`dry_run=false`) | 每批用相同范围和批量先执行 M2，再将 `preview_digest` 作为 `expected_digest` 提交。缺失或格式错误返回 422，摘要过期返回 409，拒绝时不写入。按批 savepoint 提交，保存 `legacy_id ↔ entry_id` 与水位，重放零新增 |
| M4 复核 | `GET /api/v1/probe-governance/migration/verify` | 核对映射完整性、旧 `verified` 保持 `pending`、作废未注入、重复回执未双计、单属性覆盖过宣保留原文且整体未知 |
| M5 影子对比 | `POST /api/v1/probe-governance/observe/compare` | 对比 legacy 与 V2 决策差异，不新增尝试、不扣减预算、不触发外发 |

## 灰度模式与安全回滚

维护者通过 `PUT /api/v1/probe-governance/mode` 按空间或算子切换 `legacy` → `observe` → `enforce`，每次变更记录不可变审计事件（含理由、策略版本、回退点）。任何模式切换均保持 H10 隔离与外部预算为零。

- **Web 异常**：回退静态资源版本，服务端策略与保护继续生效。
- **调度 / 协议异常**：将对应算子或空间切回 `legacy` 模式；已导入的 `ResearchEntry` 与历史在途记录保持完整，禁止通过降级删除研究历史。
- **预算 / 权限异常**：冻结新增消耗或停止对应分发，保留只读与在途对账能力。
