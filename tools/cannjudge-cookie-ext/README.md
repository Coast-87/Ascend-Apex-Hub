# CANNJudge Cookie 同步助手（浏览器扩展 + 本地接收器）

用来在浏览器登录后一键抓取 `cannjudge.cn` 的 `cannjudge_auth` Cookie，并安全推送到 **本机 `127.0.0.1` 接收器**，原子写入 `main`（主号）或 `probe`（探针号）对应的 `session.json`（权限 `0600`）。

> **安全边界**：Ascend Apex Hub 服务端严格遵循 Zero CANNJudge Cookie in DB，绝不接收或存储 CANNJudge Cookie。本工具只监听 `127.0.0.1`，要求随机 Bearer Token，拒绝普通网页跨站请求，且默认禁止把同一个 CANNJudge 账号同时写入 `main` 和 `probe`。

## 1. 启动本地接收器

零第三方依赖（仅 Python 标准库）：

```bash
python3 tools/cannjudge-cookie-ext/receiver.py
```

如需指向自定义路径（例如本地 `apex_edge.py` 正在使用的文件）：

```bash
python3 tools/cannjudge-cookie-ext/receiver.py \
  --port 18765 \
  --main-path /path/to/main_session.json \
  --probe-path /path/to/probe_session.json
```

启动后终端会打印一次 `Bearer Token`（同时保存在 `~/.cannjudge/.ext-receiver.token`，权限 `0600`）。

## 2. 安装浏览器扩展（Chrome / Edge）

1. 打开 `chrome://extensions`（Edge 为 `edge://extensions`）。
2. 打开右上角「开发者模式」。
3. 点击「加载已解压的扩展程序」，选择目录 `tools/cannjudge-cookie-ext/`。

## 3. 使用方法

1. 在日常浏览器中打开 `https://cannjudge.cn/auth/login` 并完成登录（**支持华为账号 / GitCode / 手机号密码**）。
2. 点击扩展图标，点「刷新抓取」，查看抓到的 `cannjudge.cn` Cookie、到期时间与疑似 Token 键。
   - 如果华为账号登录后没有看到 `cannjudge_auth` Cookie，可以点击「复制诊断」（仅包含 Cookie 名、Storage 键名与长度，不含任何明文），用来确认实际鉴权字段是否需要适配。
3. 选择目标槽位（`main` 主号 / `probe` 探针号），填入端口（默认 `18765`）和 `Bearer Token`。
4. 点击「推送到本地接收器」。也可以在未启动接收器时点击「下载 JSON」手动放置并执行 `chmod 600`。

## 4. 校验项

- `receiver.py` 仅接受 `cannjudge.cn` 域名 Cookie 和可选的 `auth_storage` 键；若未包含 `cannjudge_auth` 会写入并在响应和日志中给出警告（加 `--require-auth-cookie` 可改为硬拒绝）。
- 写入前自动对比另一槽位的 `user_id`，若同号返回 `409` 阻止误覆盖（确需覆盖时加 `--allow-same-account`）。
- 终端日志仅打印掩码后的 `user_id`（末 4 位）与过期时间，绝不打印 Cookie / Token 原文。
