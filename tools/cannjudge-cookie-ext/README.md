# CANNJudge Cookie 同步助手（浏览器扩展 + 本地接收器）

用来在日常浏览器登录后一键抓取 `cannjudge.cn` 登录态（支持华为账号 / GitCode / 手机号密码），并安全推送到 **本机 `127.0.0.1` 接收器**，原子写入 `main`（主号）或 `probe`（探针号）对应的 `session.json`（权限 `0600`）。

> **安全边界**：Ascend Apex Hub 服务端严格遵循 Zero CANNJudge Cookie in DB，绝不接收或存储 CANNJudge Cookie。本工具只监听 `127.0.0.1`，要求随机 Bearer Token，拒绝普通网页跨站请求，且默认禁止把同一个 CANNJudge 账号同时写入 `main` 和 `probe`。

## 1. 安装浏览器扩展（Chrome / Edge）

1. 打开 `chrome://extensions`（Edge 为 `edge://extensions`）。
2. 开启右上角「开发者模式」。
3. 点击「加载已解压的扩展程序」，选择目录 `tools/cannjudge-cookie-ext/`。
4. 记下扩展卡片上的 32 位扩展 ID（弹窗底部「连接设置」里也会显示）。

## 2. 启用弹窗一键「启动接收器」（推荐，Native Messaging）

只需安装一次（macOS / Linux，零第三方依赖）：

```bash
python3 tools/cannjudge-cookie-ext/install_native_host.py \
  --extension-id <32位扩展ID> \
  --main-path /path/to/main_session.json \
  --probe-path /path/to/probe_session.json
```

安装后在 `chrome://extensions` 点一下「重新加载」。以后只要打开弹窗点 **「启动接收器」**，Chrome 会自动在后台拉起 `receiver.py` 并自动同步配对口令，无需手动开终端或粘贴 Token。

## 3. 或者手动启动接收器

```bash
python3 tools/cannjudge-cookie-ext/receiver.py \
  --port 18765 \
  --main-path /path/to/main_session.json \
  --probe-path /path/to/probe_session.json
```

启动后终端会打印 `Bearer Token`（保存在 `~/.cannjudge/.ext-receiver.token`，权限 `0600`），粘贴进弹窗「连接设置」即可。

## 4. 使用与排查

1. 在浏览器中打开 `https://cannjudge.cn/auth/login` 并完成登录（支持华为账号 / GitCode / 手机号密码）。
2. 点击扩展图标，确认显示「已捕获」和剩余有效期。
   - 若未见 `cannjudge_auth`，可展开「明细」并点「复制无明文诊断」（仅含键名与长度，不含任何明文）。
3. 选择目标槽位（`主号 main` / `探针号 probe`），点击推送按钮即可。未启动接收器时也可点「下载 JSON」手动放置并 `chmod 600`。

## 5. 安全校验

- `receiver.py` 仅接受 `cannjudge.cn` 域名 Cookie 和可选的 `auth_storage` 键；若缺少 `cannjudge_auth` 会在响应和日志中给出警告（加 `--require-auth-cookie` 可改为硬拒绝）。
- 写入前自动对比另一槽位的 `user_id`，若同号返回 `409` 阻止误覆盖（确需覆盖时加 `--allow-same-account`）。
- 终端与日志（`~/.cannjudge/.ext-receiver.log`）只打印掩码 `user_id` 与过期时间，绝不打印 Cookie / Token 原文。
