# 协作开发规范（GitHub Flow）

本项目采用标准的 **GitHub Flow** 协作流程。提交 PR 前请先阅读 [AGENTS.md](AGENTS.md) 与 [docs/architecture.md](docs/architecture.md)。

```mermaid
flowchart LR
    Issue["Issue 立项"] --> Branch["切分支开发"]
    Branch --> Check["本地自检"]
    Check --> PR["发起 PR"]
    PR --> Auto["机器人检查与审查"]
    Auto --> Merge["Squash 合并并删分支"]
    Merge --> Deploy["部署验证 / 异常回滚"]
```

## 1. 需求与 Issue 分流

- Bug 反馈与新需求统一使用 `.github/ISSUE_TEMPLATE/` 创建 Issue。
- 小型低风险改动（错别字、单行修复、补测试）可直接开 PR；涉及架构、接口、迁移、硬门禁或多人排期的改动，先开 Issue 对齐方案。
- 在 PR 正文使用 `Closes #<Issue号>` 关联任务，合并后自动关单。

## 2. 分支命名与生命周期

- `main` 为受保护分支（Ruleset `protect-main`），**禁止直接 push、force-push 或删除**，要求线性历史。
- 所有改动均从最新 `main` 拉出独立短期分支（单一职责、尽量小 PR）：
  - `feat/<简短描述>`：新功能
  - `fix/<简短描述>`：缺陷修复
  - `hotfix/<简短描述>`：线上紧急修复
  - `refactor/<简短描述>`：重构（保持外部行为等价）
  - `docs/<简短描述>`：文档
  - `chore/<简短描述>`：CI、依赖、工程配置
- 仓库仅允许 **Squash and merge**，合并后自动删除远端源分支；及时同步本地 `main` 并清理旧分支。

## 3. 提交信息与 PR 标题规范

采用 Conventional Commits，**Squash 合并时 PR 标题即为最终 `main` 提交标题**：

```text
<type>(<scope>): <简明描述>
```

示例：`fix(command-center): expire stale agents`、`feat(platform): add task retry limit`、`chore(ci): add Bark notification workflow`。

## 4. 本地开发与提交前检查

```bash
# 安装锁定依赖
uv sync --locked

# Python Lint 与格式检查（必跑）
uv run --locked ruff check
uv run --locked ruff format --check

# 修改数据库模型或迁移时（必跑）
uv run --locked alembic upgrade head --sql

# 修改 Web 前端静态资源时（必跑）
node --check app/web/assets/commander.js
node --check app/web/assets/platform.js

# 涉及后端 / 迁移 / 容器 / 数据库连接时（必跑）
bash tests/integration.sh
bash tests/smoke.sh
```

> 改动 `app/web/assets/*` 时，必须同步递增 `app/web/index.html` 与 `app/web/assets/platform.js` 中对应的 `?v=` 查询版本号，避免浏览器缓存旧文件。

## 5. 自动化机器人与 PR 门禁

### 合并硬门禁（`protect-main`）
1. 必选检查 **`CI/verify`** 通过，且分支与 `main` 保持最新（严格模式）。
2. 至少 **1 名协作者 Approve**，高风险路径需经 [CODEOWNERS](.github/CODEOWNERS) 批准；推送新提交自动重置过期批准。
3. 所有评审讨论（review conversation）均已标记 Resolved。

### 常驻机器人一览

| 机器人 / 工作流 | 触发方式 | 作用 |
| :--- | :--- | :--- |
| **`CI/verify`** | `push` / `pull_request` | Ruff、Alembic SQL、`integration.sh`、`smoke.sh` |
| **`PR Labeler`** | `pull_request`（同仓） | 按 [.github/labeler.yml](.github/labeler.yml) 自动打领域与 `needs-review` 标签 |
| **`PR Guard`** | `pull_request` | 检查前端 `?v=` 版本号，汇总高风险路径提醒 |
| **`Dependency Review`** | `pull_request` | 拦截新增 `high` 及以上漏洞依赖 |
| **`CodeQL`** | `push` / `pull_request` / 每周一 | Python + JS/TS 静态安全扫描 |
| **`Auto-Merge`** | `pull_request`（同仓） | 对带 `automerge` 标签且未命中阻塞标签/高风险路径的 PR 自动开启 Squash Auto-merge（仍受 `protect-main` 约束） |
| **`Bark Notify`** | `pull_request`（同仓）/ `workflow_run` 失败 | 推送新 PR、已合并与 CI/CodeQL 失败（需在 Actions Secrets 配置 `BARK_URL`） |
| **`CodeRabbit`** | GitHub App + [.coderabbit.yaml](.coderabbit.yaml) | 中文代码初审；public 仓少于 10 Stars 时需勾选 `Trigger review` 或评论 `@coderabbitai review` 手动触发 |

> **多人未全部入仓的过渡期**：当前全仓 CODEOWNER 为 `@Coast-87`，在第二位维护者进仓前，管理员可在必选检查全部绿灯后使用 `bypass_mode: "pull_request"` 完成 Squash 合并；新成员进仓后将其补入 [CODEOWNERS](.github/CODEOWNERS) 即可无缝切换为多人双审。

## 6. 合并、部署与回滚

- **合并后部署**：合入 `main` 不会自动重启线上服务，需按运维流程拉取最新代码并执行备份（`scripts/backup.sh`）后滚动/重建部署，检查 `/health/live` 与 `/health/ready`。
- **代码回滚**：使用 `git revert <squash-commit-sha>` 另开 PR 回滚，禁止对 `main` 强推覆盖历史。
- **迁移回滚**：新增迁移需尽量保持向后兼容；涉及破坏性变更必须单独 PR 并附回滚/恢复方案。

## 7. 热修（Hotfix）流程

1. 从最新 `main` 切出 `hotfix/<简短描述>`。
2. 仅做最小可验证修复并补充回归测试。
3. PR 标题注明影响与回滚方式，必选检查通过并审批后快速 Squash 合并部署。
4. 线上恢复后补充根因记录或对应测试。

## 8. 数据与安全底线

- 严禁提交 `.env`、生产密码、API Token、`apx_...` 凭据、Cookie 或内部私有数据（仓库为 public）。
- 示例与测试夹具统一使用自建合成数据。
- 涉及 `AGENTS.md` 中的十大铁律、提测硬门禁或 RLS 多租户隔离变更，必须单独提 PR 并由维护者评审批准。
- 安全漏洞请按 [SECURITY.md](SECURITY.md) 通过 GitHub 私密安全公告上报，勿在公开 Issue/PR 披露细节。
