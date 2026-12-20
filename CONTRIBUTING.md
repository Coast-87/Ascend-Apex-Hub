# 协作开发指南（CONTRIBUTING）

欢迎参与 **Ascend Apex Hub** 多人协同开发。提交 PR 前请先阅读 [AGENTS.md](AGENTS.md) 与 [docs/architecture.md](docs/architecture.md)。

## 1. 分支与合并策略

- `main` 为受保护分支，**禁止直接 push、force-push 或删除**。
- 所有改动必须从最新 `main` 拉出独立分支：
  - `feat/<简短描述>`：新功能
  - `fix/<简短描述>`：缺陷修复
  - `refactor/<简短描述>`：重构（保持外部行为等价）
  - `docs/<简短描述>`：文档
  - `chore/<简短描述>`：CI、依赖、工程配置
- 仓库仅允许 **Squash and merge**，合并后自动删除远端源分支，保持线性清晰的提交历史。

## 2. 提交信息规范

采用 Conventional Commits：

```text
<type>(<scope>): <简明描述>
```

示例：`fix(web): align probes/facts permission guard`、`feat(platform): add task retry limit`。

## 3. 本地开发与提交前检查

```bash
# 安装锁定依赖
uv sync --locked

# Python Lint 与格式检查（必跑）
uv run --locked ruff check
uv run --locked ruff format --check

# 若修改数据库模型或迁移（必跑）
uv run --locked alembic upgrade head --sql

# 若修改 Web 前端静态资源（必跑）
node --check app/web/assets/commander.js
node --check app/web/assets/platform.js

# 集成测试与容器冒烟（涉及后端/迁移/容器时）
bash tests/integration.sh
bash tests/smoke.sh
```

> 改动 `app/web/assets/*` 时，请同步递增 `app/web/index.html` 与 `app/web/assets/platform.js` 中对应的 `?v=` 查询版本号，防止浏览器缓存旧文件。

## 4. PR 审查与合并门禁

合入 `main` 必须同时满足：

1. CI 必选检查 **`verify`** 通过（且分支需与 `main` 保持最新）。
2. 至少 **1 名协作者审查通过**，且关键路径需经 [CODEOWNERS](.github/CODEOWNERS) 批准；推送新提交会自动重置过期批准。
3. 所有评审讨论（review conversation）均已解决（Resolved）。

## 5. 数据与安全底线

- 严禁提交 `.env`、生产密码、API Token、`apx_...` 凭据、Cookie 或内部私有数据。
- 示例与测试夹具统一使用自建合成数据。
- 涉及 `AGENTS.md` 中的十大铁律、提测硬门禁或 RLS 多租户隔离变更，必须单独提 PR 并由维护者评审批准。
