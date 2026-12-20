# 安全策略（SECURITY）

## 支持版本

当前仅对 `main` 分支的最新提交提供安全修复。

## 漏洞上报方式

**请勿在公开 Issue 或 PR 中直接披露漏洞细节、利用脚本或泄露凭据。**

请通过 GitHub 私密安全公告（Private Vulnerability Reporting）上报：

- <https://github.com/Coast-87/Ascend-Apex-Hub/security/advisories/new>

上报时请尽量包含：

1. 受影响的接口、模块或提交 SHA。
2. 最小复现步骤或概念验证说明（脱敏）。
3. 潜在影响范围（如 RLS 跨空间越权、凭据泄露、提权或远程执行）。

## 关键安全边界

- 所有租户/知识空间查询必须经 PostgreSQL RLS 与服务端身份/Scope 校验控制。
- 生产环境务必为 `POSTGRES_PASSWORD`、`APEX_API_PASSWORD`、`APEX_WORKER_PASSWORD`、`APEX_GLOBAL_ADMIN_TOKEN` 与 `APEX_CREDENTIAL_KEY` 配置独立随机密钥。
- 若发现误提交密钥或 Token，请**立即轮换凭据**并通知仓库管理员清理历史。
