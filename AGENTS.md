# Ascend Apex Hub 仓库约定

Hub 和 Ascend Apex Skill 独立维护。修改领域模型、接口或迁移前，阅读 [架构与数据边界](docs/architecture.md)。

## Skill 兼容性

- 接入 Hub 时保留上、中、下、瓶颈四阶段、B1–B5、SATURATED 分支和原路由。保留 `plateau_streak >= 3` 熔断、`<50: +3.0`、`50–65: +1.5`、`>65: +0.8` 分档、单题 YAML 覆盖，以及 `vis_sum` 降幅 ≥8% 和本地 geomean ≥1.08 的漂移复核。
- 保留 `msprof` 校准、warm/first3、L0–L3 优化顺序、单变量 A/B、反盲区五类矩阵、五道提测硬门禁与 A/B/C/D 动作。保留提测审批、`latest` 防护、备份、dry-run、`--confirm-submit --note` 和只读模板字节校验。Hub 接入仅处理知识与证据。
- 保留四问蒸馏的时机和写回语义。将共享写入提交为待审候选，在实际发布前把收件回执显示为候选状态。保留原四张交付卡、`render-banner`、渐进披露、Gemini 白名单和 `.txt` 资源还原机制。Skill 可从只读目录运行。
- 分开处理知识存储层、证据等级和优化杠杆。保留 910B/dav_c220/CANN 9.1.0 十大铁律及 `HARD_BAN` 作用域。涉及硬门禁或铁律实质变更时，提交独立变更并取得维护者批准。
- 接入改动集中在 I/O、缓存、证据和可靠性。改动旧 Skill 的轮次结算外围逻辑时，用 golden fixtures 验证合法输入的判定等价，并覆盖同一 submission 回放。

## 数据与验证

- 提交到公开仓库的示例使用自建合成数据。凭据放在本地环境或密钥管理器中。知识空间默认私有，共享由服务端的身份、权限和空间策略控制。
- 模型、向量和来源数量用来辅助审查。晋升与发布依据可核验的证据和确定性门禁。
- 提交前运行 `uv run --locked ruff check` 和 `uv run --locked ruff format --check`。涉及容器、迁移或数据库连接时，运行 `bash tests/smoke.sh`。
- 提交 PR 前必须先由独立只读子代理完成代码审查，修复其确认的问题（或记录不采纳理由），并在 PR 描述中注明审查结论与验证结果。
