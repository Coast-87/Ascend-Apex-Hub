# Ascend Apex Hub v3.1

战队共享赛况、版本、提测回执和实测结论。本地 Agent 与队员负责优化、测速和审批。Hub 用 PostgreSQL 管理写锁、三指针、配额、双轨校验与审计。运行五页工作台不需要模型服务。

**同一届的两批题目使用同一个 Hub。** 完成[第二批切换](docs/first-batch.md#切换到第二批)后，工作台默认进入第二批 `b2`，初始评测阶段公开 10/50 点。用顶部选择器进入第一批 `b1` 查看历史和复盘。每个浏览器标签页独立选择。未切换的空间沿用原默认批次。账号、配额、NPU 和审核通过的通用知识共用，同名题的探针、写锁、源码和成绩分别管理。

已有 v3.0 或 v3.1 数据库可备份后升级到 0042。旧平台 0039 只在[隔离恢复副本上接续第一批](docs/first-batch.md)，原库与源码卷保留。下方建库命令只用于空环境演练。

## 五页工作台

| 页面 | 在这里完成 |
| --- | --- |
| 首页 | 问候与天气、排名、总分、卡池、今日主号余量、24 小时变化、待验收项、交接和战队动态 |
| 战队总览 | 绑定榜单后查看排名与加权缺口。队长发公告，队员按题留备注。抽屉内领锁、验收、恢复、查探针、导出凭证 |
| 知识与探针 | 查询已生效知识、人工提审、预约与回填，下载两套静态技能包 |
| 提测与配额 | 按轨道、题目、类型与结果查提测。核对预留、保护锁、通道授权、Cookie 有效期与 910B 占用 |
| 设置与审计 | 邀请与角色管理、按题授权、策略设置、查看隔离与访问审计、接入 MCP、浏览器插件和提测 CLI |

首页仅记录黄金版推进、恢复、隔离拦截、交接和新知识发布。Cookie 过期风险在首页持续可见，两个通道共用一条 24 小时告警窗口。预报由服务端从 Open-Meteo 获取，使用预设城市中心坐标。预报过期或不可用时，其他功能可继续使用。

## 在隔离环境启动

准备 Docker Compose v2、Python 3.12、uv 和 Node.js。开发机只监听回环地址。选择独立项目名，以下命令需要在同一个 shell 中执行。已有本地配置时保留原文件，使用私有环境注入新项目的随机数据库口令。

```bash
export COMPOSE_PROJECT_NAME=apex-v31-demo
export APEX_HTTP_PORT=8012
export POSTGRES_PASSWORD="$(openssl rand -hex 24)"
export APEX_API_PASSWORD="$(openssl rand -hex 24)"
export APEX_WORKER_PASSWORD="$(openssl rand -hex 24)"
docker compose up -d --build --wait
docker compose run --rm --no-deps migrate python -m app.admin create-space demo team-a
```

保管好为新库设置的密码。记录输出的空间和战队 UUID，设置本地变量 `SPACE_ID` 和 `TEAM_ID`。在可信终端为首位队长建号。已有同名用户时该命令会重置密码，只在新库首次执行。

```bash
docker compose run --rm --no-deps migrate python -m app.admin create-user captain \
  --display-name 队长 --role maintainer --space "$SPACE_ID" --team "$TEAM_ID"
```

按[材料策略](docs/material-policy.md)登记输出的用户 UUID。使用本地、未跟踪的 Compose 覆盖文件，为 API 只读挂载策略目录并设置 `APEX_MATERIAL_POLICY_FILE`。确保容器内 UID 10001 可读。重建 API 后在 [本机登录页](http://127.0.0.1:8012/login) 登录。私有接口默认拒绝无授权身份，**邀请加入战队或生成个人令牌后仍需单独登记该用户或 Agent 的 UUID**。给源码协作者授予相应题目的读取权限。部署方的账号绑定和题目权限是两层独立检查。

1. 队长在设置页录入题目与权重、绑定线上榜单队名、核对配额策略并登记平台模板、公开参考和独立壳。榜单 MCP 地址由 `APEX_BOARD_MCP_URL` 指定。未绑定队名时后台不向榜单发送请求。
2. 查看[统一本机提测说明](docs/submission.md)，下载插件与 CLI，确认账号、预检、授权与恢复预留。默认 dry-run。实提和恢复都需要操作者明确确认并提供说明。超时用原请求对账，禁止直接重发。
3. 可选接入 [Gemini OAuth](docs/mcp-oauth.md)、[本机 NPU 状态上报](docs/npu.md)。先核准访问边界，再按需启用。反代参考 [Caddy 示例](docs/caddy-snippet.Caddyfile)。

## 批次、题目版本和评测阶段

| 遇到的变化 | 队长操作 | 沿用的内容 |
| --- | --- | --- |
| 发布第二批题目 | 在已预建的 `b2` 中登记实际题目、模板与权限 | 通用知识按原证据和条件复用，题目经验留在原批次 |
| 同题规格、模板变更 | 结清该题在途单，交接写锁，再创建题目新版 | 旧题版保留可查，新版重新登记参考、授权并独立建账 |
| 新增公开测试点 | 结清本批在途单，开始下一阶段，填写累计公开点数 | 保留黄金源码与各次回执。新阶段获准复测或恢复原黄金版，取得 AC 和分数后再显式校准 |

阶段按实际公布情况追加。探针只在同批次、同题版、同阶段内去重。公开点回填允许仅记录实测点。榜单总分取平台累计值，不能把两批总分相加。多批次或换阶段后，队长需在「绑定队名与题目」中核对每题对应的单题榜单编号。编号未确认时保留平台总榜与本批流水，隐藏外部单题分和加权缺口。详见[架构与数据边界](docs/architecture.md)。

## 版本和提测

- 读状态、查知识、分析 PMU 或运行独立壳探针均不占用主线写锁。主线写入必须同时持有效锁、匹配 `expected_parent_rev` 和 `golden_sha256`。新题为 0 和 null。锁默认 30 分钟，可设 30–180 分钟。交接卡上限 10 行。
- 正式提测先原子预扣并保存源码与验证材料，本机发给平台。收到平台编号即更新 `latest`，最终结果在同一条记录结算。验收未退化的 AC 版本后，原 `golden` 成为 `previous_golden`。恢复按新提交计费，`latest` 指向恢复回执，源码摘要与 `golden` 相同。
- 四种类型分别是首提、复测、重试、恢复。北京时间零点重置当日统计，待回执单占用名额。截榜保护开启时只允许恢复。对平台已出号的单据禁止撤销扣费。
- 从所选批次流水或按 v3 提交 ID 下载 ZIP。包中含源码、文件与整包材料摘要、父版本、数据库时间、测试摘要、平台回执和访问审计。详见[架构与数据边界](docs/architecture.md)。

## 远程 MCP 与 Skill

远程 Streamable HTTP 入口为 `/api/mcp`，9 个工具及参数见[轻量接入说明](skills/ascend-apex-thin/SKILL.md)。只读工具无自动续锁和外发副作用。保留本地 `app.mcp_bridge` 的知识接口与四问蒸馏、签名快照和离线 outbox。

| 用途 | 工具 |
| --- | --- |
| 读取 | `wf_get_op_overview`、`wf_query_kb`、`wf_query_probes` |
| 写锁 | `wf_claim_task`、`wf_heartbeat`、`wf_release_task` |
| 预约与写入 | `wf_reserve_probe`、`wf_sync_submission`、`wf_submit_fact` |

- [ascendc-op-contest-kit](skills/ascendc-op-contest-kit/SKILL.md) 负责 910B 本地开发、单变量实验和提测前验收。
- [ascend-apex-probe](skills/ascend-apex-probe/SKILL.md) 在本地做条件推演和证据复核。向 Hub 回填结论、桶图和读数，原始研究档案留在本机。
- 静态包从 `/api/v1/skills/contest-kit.zip`、`/api/v1/skills/probe.zip` 下载。对应的 `/manifest` 接口可核对文件清单和摘要。

## 备份与验证

在正确的 Compose 项目下执行 `bash scripts/backup.sh <新文件路径>`，同时保存 PostgreSQL 自定义格式备份和运行中 API 卷的快照归档。运行 `bash scripts/restore.sh <备份文件> <新暂存库名>` 只恢复数据库。源码卷压缩包应在独立空目录核验和恢复。封存副本应离开日常轮转目录，校验摘要并控制读取权限。

```bash
uv sync --locked
uv run --locked ruff check
uv run --locked ruff format --check
uv run --locked alembic upgrade head --sql > /dev/null
node --test tests/web*.mjs
APEX_LOAD_TEST=1 bash tests/integration.sh
bash tests/smoke.sh
```

集成测试使用临时 PostgreSQL 和合成赛题数据，模拟评测平台。旧 Skill 轮次结算对照测试另需 `APEX_TEST_BASELINE_ZIP` 指向原版 v1.1.0 校验通过的压缩包。参见[v3.1 验收](docs/v31-acceptance.md)、[v3.0 基线](docs/acceptance.md)及[贡献指南](CONTRIBUTING.md)。
