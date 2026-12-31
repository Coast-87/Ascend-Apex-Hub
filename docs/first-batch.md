# 从 v2.0 备份保留第一批

同一届的两批题共享账号与通用知识。先看数据库版本。已有 v3.0（`0040_team_ledger`）可按常规流程升级到 `0041_competition_batches`。以下步骤只适用于含完整 v2.0 控制面表的 `0039_mcp_oauth` 备份。旧代码中的 H11 是库结构标识。

## 在隔离环境恢复

1. 单独保存原数据库备份、配套的 `.snapshots.tar.gz`、源码卷和对应版本的代码。保留原件，先用副本演练。数据库备份只包含库内记录，无法还原外部源码文件。
2. 使用全新的本机 PostgreSQL 17 实例和独立卷，端口仅绑定回环地址。禁止使用指向线上服务的代理或隧道。不要启动 API、Worker 或其他客户端。实例需要同名的 `apex_hub_api`、`apex_hub_worker` 两个低权 NOLOGIN 角色，以恢复原有权限和行级策略。下例假定使用独立实例的管理员，从受保护的进程环境提供端口、账号及认证信息，`BACKUP_FILE` 指向可信的自定义格式备份。

```bash
(
set -euo pipefail
export PGHOST=127.0.0.1 PGHOSTADDR=127.0.0.1
: "${PGPORT:?请指定隔离实例端口}" "${PGUSER:?请指定隔离实例管理员}" "${BACKUP_FILE:?请指定备份}"
psql -X -v ON_ERROR_STOP=1 -d postgres -c 'CREATE ROLE apex_hub_api NOLOGIN; CREATE ROLE apex_hub_worker NOLOGIN;'
createdb --template=template0 h11_stage_first
pg_restore --dbname=h11_stage_first --single-transaction --exit-on-error --no-owner "$BACKUP_FILE"
)
```

3. 通过本机密钥管理工具向迁移进程注入 `APEX_STAGE_DB_URL`。它须使用 `postgresql+psycopg`，显式给出管理员、`127.0.0.1` 或 `::1`、端口及 `h11_stage_first`，不带查询参数。脚本不使用应用的默认连接。将确认参数换成实际恢复库名，须以 `h11_stage_` 开头。不要给原库改名。

```bash
uv run --locked python -m scripts.stage_first_batch --confirm h11_stage_first
```

归档、升级与摘要写入在一个事务中完成。检测到其他客户端、版本不符、表缺失、已有归档或归属缺失会中止。迁移成功会输出各类非空摘要数量。普通 Alembic 入口遇到旧控制面仍会停止。

## 核对与切换

- 原身份、权限、会话、通用知识、签名快照、证据和审计保留。旧库和副本不得同时对外服务。切换前核对账号授权、知识版本和签名，确认最终备份后旧库没有新增写入。
- 旧控制面的 33 张表和专用函数移至 `h11_archive`，撤销 API 和 Worker 权限，解除归档表指向活动表的外键，防止后续更改级联到归档。旧源码路径、补丁、诊断信息及未确认记录仅供受控归档核查。外部源码卷保持隔离。
- 第一批题单沿用 `op_configs`。第一批的 `GET /api/v1/batches/b1/history` 按空间和战队只读返回题目分数与基线版本、有平台编号的回执索引、已验证或已固定的探针结论。可按 `op_slug` 和 `kind` 筛选。旧记录不产生新的提交、指针、探针预约或评测分数。
- 用恢复库管理员核对下列结果。预期版本为 `0041_competition_batches`，题目数按配置和状态的并集统计，归档中的无编号回执和已废弃探针不计入摘要。首次迁移后新流水应为空。验证通过后按独立部署流程切换至已核对的副本。若需回退，停止新写入并保留副本，使用原备份和对应版本代码恢复。

```sql
SELECT version_num FROM alembic_version;
SELECT kind, count(*) FROM v3_first_batch_history GROUP BY kind;
SELECT count(*) FROM h11_archive.op_configs FULL JOIN h11_archive.op_states USING (space_id, op_slug);
SELECT count(*) FROM h11_archive.judge_submissions WHERE btrim(submission_id) <> '';
SELECT count(*) FROM h11_archive.probe_facts WHERE status IN ('verified', 'pinned');
SELECT count(*) FROM v3_submissions;
```

## 合成数据演练

`bash tests/integration.sh` 在临时 PostgreSQL 中使用精简的旧表样本。若本地有旧版本提交，以下命令可使用原始迁移链复测。测试仅生成合成数据。

```bash
legacy=$(mktemp -d)
git archive cab7b32 migrations/versions | tar -xf - -C "$legacy"
APEX_TEST_LEGACY_MIGRATIONS="$legacy/migrations/versions" \
  PYTEST_ADDOPTS='tests/test_stage_first_batch.py' bash tests/integration.sh
```
