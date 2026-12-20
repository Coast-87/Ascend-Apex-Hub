## 变更说明
<!-- 简要说明本次改动解决什么问题、行为有什么变化 -->

## 变更类型
- [ ] `feat`: 新功能
- [ ] `fix`: Bug 修复
- [ ] `refactor`: 重构（无行为变更）
- [ ] `docs`: 文档更新
- [ ] `chore`: 工程化 / CI / 依赖调整

## 影响范围
- [ ] 后端 API / 业务逻辑（`app/`）
- [ ] 数据库迁移（`migrations/`）
- [ ] Web 前端控制台（`app/web/`）
- [ ] Skill / Edge 客户端（`skills/`、`clients/`）
- [ ] CI / 部署 / 文档（`.github/`、`docker-compose.yml`、`docs/`）

## 关联 Issue
<!-- 如：Closes #123 -->

## 自检清单
- [ ] PR 标题符合 Conventional Commits（Squash 合并时将作为最终提交标题）
- [ ] 已运行 `uv run --locked ruff check` 和 `uv run --locked ruff format --check`
- [ ] 若改动迁移/模型，已运行 `uv run --locked alembic upgrade head --sql`
- [ ] 若改动前端（`app/web/`），已运行 `node --check` 并核对静态资源 `?v=` 版本号与后端路由契约
- [ ] 若涉及容器/迁移/数据库连接，已运行 `bash tests/smoke.sh`（或由 CI `verify` 覆盖）
- [ ] 确认未提交真实密钥、Token、生产 Cookie 或私有赛题数据；知识空间与 RLS 权限约束未被破坏
- [ ] 如涉及 `AGENTS.md` 中的十大铁律或提测硬门禁变更，已单独提交并说明回滚方案
- [ ] （可选）如为非高危同仓 PR 且希望通过门禁后自动合并，已添加 `automerge` 标签

## 测试与验证结果
<!-- 贴上关键检查结论或前后对照 -->

## 风险与回滚说明
<!-- 无风险可填“无；revert 本次 squash commit 即可” -->
