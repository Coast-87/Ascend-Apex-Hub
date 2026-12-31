# 用 Gemini 连接 Hub 的远程 MCP

Hub 提供 OAuth 2.0 授权码流程，强制 PKCE S256。Gemini 请求 `/api/mcp`，浏览器在 Hub 登录并取得用户确认。客户端只收到 MCP 令牌，无需填写 Hub 口令、Agent 密钥或 Google API Key。

## 部署

1. 先按[材料策略](material-policy.md)配置受控环境。测试时使用合成空间和数据。模型对话和工具上下文的对外传输保持关闭。提测通道由部署方单独配置，OAuth 不授予提测权限。
2. 账号需加入目标战队，拥有未过期的个人 Agent，至少具有 `knowledge:read`。可通过工作台「一键接入 → 生成凭证」建立个人 Agent。请分别在该空间的材料策略中登记用户 UUID 和 Agent UUID，二者均需有效的 `internal` 授权。无主凭证、其他成员的 Agent 和其他战队的 Agent 不会出现在授权页。
3. 在 API 进程配置下列环境变量。Compose 从本地 `.env` 传入，材料策略文件沿用私有挂载。签发者必须是从浏览器和客户端访问的同一个 HTTPS 源地址，包含非默认端口，省略路径、查询串和片段。本机调试可用 `http://127.0.0.1:8000`。留空时 OAuth 关闭，原有 `apx_` 访问方式继续有效。

```dotenv
APEX_MCP_OAUTH_ISSUER=https://hub.example.com
APEX_MCP_OAUTH_GOOGLE_REDIRECTS=0
```

4. Compose 部署执行 `docker compose up -d --build api`，依赖的 migrate 服务会运行迁移。独立部署先用迁移身份运行 `uv run --locked alembic upgrade head`，再重启 API。迁移 `0039_mcp_oauth` 创建三张表并为 API 角色开启行级访问控制。
5. 反向代理需将 `/.well-known/*`、`/oauth/*`、`/login`、`/manage/assets/*`、`/api/v1/auth/*` 和 `/api/mcp` 转发至 Hub，保留认证头。参考 [Caddy 示例](caddy-snippet.Caddyfile)。启用 OAuth 时，Compose 会关闭 Uvicorn 访问日志，网关日志也应排除认证头、请求正文和授权查询串。每个 API 进程按来源地址限制每分钟注册 30 次、换码和刷新共 120 次，超限返回 429。未配置可信代理时，代理后的客户端共享额度。多实例部署请在网关统一限流。

## Gemini CLI

在工作台「一键接入 → Gemini OAuth」复制配置，或将下列服务合并到 `~/.gemini/settings.json`。同名配置里若已有静态 `Authorization` 或旧的 SSE `url`，先移除这两个字段。

```json
{
  "mcpServers": {
    "ascend-apex": {
      "httpUrl": "https://hub.example.com/api/mcp"
    }
  }
}
```

重启 [Gemini CLI](https://geminicli.com/docs/tools/mcp-server/)，运行 `/mcp auth ascend-apex`。核对本机随机端口的回调地址和当前战队，选择 Agent 并授权。使用 `/mcp list` 检查连接。授权页默认仅授予读取。确有需要时勾选写入，可在原有权限内领取写锁、回填探针、提交知识候选、补录已授权回执和验收黄金版。知识候选须经人工批准。维护者权限不会委托给 Gemini。

## Gemini 网页版

仅在允许连接 Google 的独立环境中将 `APEX_MCP_OAUTH_GOOGLE_REDIRECTS=1` 并重建 API 容器。该设置允许 [Google 公布的回调](https://developers.google.com/connected-apps/mcp/oauth) 中正式、沙箱和测试域名上的 `/r/<id>`、`/a/<id>`，以及 Antigravity 的固定回调。每次授权和换码仍要精确匹配注册时的完整回调地址。

在具备[自定义应用入口](https://support.google.com/gemini/answer/17209137?hl=en)的 Gemini 网页版中打开 Settings → Connected Apps → Custom apps，输入 Google 能访问的 `https://hub.example.com/api/mcp`。Hub 提供动态注册，客户端可自动获得 ID 和必要的客户端密钥。按浏览器提示登录 Hub 并确认权限。未获准外传的工作空间请保持 Google 回调关闭。

## 验证和撤销

```bash
curl -si -X POST https://hub.example.com/api/mcp
curl -fsS https://hub.example.com/.well-known/oauth-protected-resource/api/mcp
curl -fsS https://hub.example.com/.well-known/oauth-authorization-server
```

首条请求预期返回 `401`，`WWW-Authenticate` 包含 `resource_metadata`。后两条应直接返回 JSON，资源标识为完整的 MCP URL。Hub 也在根路径 `/.well-known/oauth-protected-resource` 提供相同元数据。若缺少发现信息，检查签发者配置和反代。没有可选 Agent 或收到 `403` 时，检查当前战队、凭证归属与两项材料授权。

| 端点 | 行为 |
| --- | --- |
| `POST /oauth/register` | JSON 动态注册。支持 `none`、`client_secret_basic`、`client_secret_post`。CLI 使用回环回调，注册后端口固定。 |
| `GET /oauth/authorize` | 浏览器确认。仅支持 `response_type=code`、`scope=mcp` 和 S256。回传客户端的 `state` 和签发者 `iss`。 |
| `POST /oauth/token` | 表单换码和刷新。若客户端省略 `resource`，仅绑定当前 Hub 的 `/api/mcp`。其他资源会被拒绝。 |
| `POST /oauth/revoke` | 客户端按注册的方式认证并提交表单字段 `token`。提交访问令牌或刷新令牌均撤销该次授权。 |

授权码仅可使用一次，有效期 2 分钟。访问令牌最长 1 小时，刷新令牌每次轮换，授权最长 30 天。重复使用已消费的有效授权码或刷新令牌会撤销整次授权。令牌仅用于 MCP，无法调用普通 REST。撤销原 Agent 后，其全部委托停止生效。账号禁用、成员移除、权限不足、材料授权过期也会阻止后续访问。浏览器退出登录不会自动撤销已确认的委托。
