# 使用已有 Apex Key 接入本地探针端

适用于已经使用 Apex MCP、有本机 CANNJudge 探针账号的队员。每位队员继续保管原来的一把 Apex Key。部署方需要为对应 Agent 授权一次，并为 API 服务配置会话密钥。仅有 MCP 权限、空间已开放探针通道、能读取接入页面，均不足以接单。

## 队员先做接入检查

1. 核实 Hub 地址和目标空间。使用当前版本的「一键接入 → 本地提测端 → 探针端 → 仅检查接入」，或在可信机器上运行下方命令。将已有 Key 通过本机私有环境注入 `APEX_HUB_TOKEN`。单独的 `APEX_JUDGE_TOKEN` 优先，使用原 MCP Key 时应确保该进程没有设置它。不要把令牌写进命令行、截图或工单。
2. 仅向维护者提供现有 Key 的 Agent UUID、约定的节点标签及[本地计算的账号指纹](material-policy.md#judge-channels)。维护者也可从原凭据的签发记录核对 UUID。账号指纹为本地 `user_id` 或 `uid` 去除首尾空白后，UTF-8 字节的 SHA-256 前 16 位小写十六进制。**禁止发送 Key、账号 ID、Cookie 或会话文件。**
3. 维护者完成下节配置后，在这个进程明确选择探针用途。以下命令只检查授权和本地登录态的结构，不注册、不领取、不消费额度，也不联系 CANNJudge。

```bash
export APEX_HUB_URL=https://your-hub.example.com
export APEX_EDGE_JUDGE_KIND=probe
python3 clients/apex_edge.py run --role submitter --kind probe \
  --session ~/.cannjudge/session.json --check-enrollment
```

成功时会显示 `judge_enrollment_ready`、用途、节点标签和模式。复用 Key 时模式为 `short_lived`，专用令牌为 `dedicated`。这不能证明外站仍接受 Cookie。登录文件需要账号 ID 和非空 `cookies` 列表，已知过期的登录态要在本机重新登录。标签可省略，指定时必须与服务端一致。

**只有确认允许实际接单后**，再选择「启动并轮询」或去掉 `--check-enrollment`。即使只用 `--once` 也可能执行真实任务。持续运行时由 Edge 自动续期，网络错误不会触发重新发送。主号、其他用途和 `--role both` 继续使用[原有专用凭证流程](material-policy.md#judge-channels)。建议按操作系统用户、状态目录和账号隔离不同进程。

## 维护者部署

1. 核对在途单和积压队列。先保留原策略并保持新通道关闭。同步升级读取策略的全部服务、Web 静态资源和单文件 Edge。旧服务会拒绝未知策略字段，旧客户端无法换取短期会话。此变更不需要迁移数据库。原部署未新增授权时沿用原专用令牌流程。
2. 通过私有密钥管理器为所有 API 副本注入相同的 `APEX_JUDGE_SESSION_KEY`，使用独立的 Fernet 格式随机密钥，可由 `cryptography.fernet.Fernet.generate_key()` 生成。该密钥仅供服务端使用，不发给队员、不交给浏览器或 Edge，不复用其他服务密钥。使用 HTTPS，禁止记录请求授权头及换票响应。缺失或格式无效时停用短期会话。
3. 在只读 `APEX_MATERIAL_POLICY_FILE` 中找到此空间已有 Key 对应的 `subjects[agent_id]`，核对所属团队和用户、`internal` 身份、原 `proposals:write` 权限和有效期。网页用户 UUID 与 Agent UUID 分开授权。保留原审批信息，增加 `probe_enrollment`。下例仅展示相关片段，全部值均为合成示例。合并时保留其他主体和原有开关，原子替换文件并更新 `revision`。同一空间的节点标签与账号指纹在两种绑定中都必须唯一。未批准主号时保持 `main` 关闭。

```json
{
  "00000000-0000-4000-8000-000000000001": {
    "revision": "00000000-0000-4000-8000-000000000012",
    "judge_channels": {"probe": true, "main": false},
    "subjects": {
      "00000000-0000-4000-8000-000000000003": {
        "role": "internal",
        "approval_id": "00000000-0000-4000-8000-000000000004",
        "expires_at": "2030-01-01T00:00:00Z",
        "probe_enrollment": {
          "kind": "probe",
          "label": "team-probe-01",
          "account_fingerprint": "0123456789abcdef",
          "approval_id": "00000000-0000-4000-8000-000000000013",
          "expires_at": "2029-12-01T00:00:00Z"
        }
      }
    }
  }
}
```

4. 在授权范围内显式启用 `judge_channels.probe`，再让队员做只读预检。探针会话只适用于单独获准的内部 Agent，不能与主号评审授权混用。指纹用于核对绑定，不能远程证明物理机器或 Cookie 归属，因此仍需信任本机和所用执行器。原凭证的 MCP 权限保持不变。

## 接口与故障定位

`GET /api/v1/judge/channels` 仍返回 `probe` 和 `main`。已配置复用的空间对内部身份额外返回 `probe_enrollment` 状态，网页不接收具体账号绑定。HTTP 200 且两个开关为 false、无 binding，单凭这一结果无法区分旧版本、部署配置和当前授权。请依次核对部署版本、空间策略、Agent UUID、授权有效期和本机用途。

| 观察到的状态 | 如何处理 |
|---|---|
| `SPACE_ENABLED` | 网页可展示命令，最终以本机原 Key 预检为准。 |
| `READY` | 该 Agent 可申请探针会话，仍需匹配本机账号及标签。 |
| `CHANNEL_CLOSED`、`EXTERNAL_GATE_DISABLED` | 核对本机 `APEX_EDGE_JUDGE_KIND`、空间通道开关、版本和凭证绑定。 |
| `PROBE_SESSION_DISABLED` | 检查 API 副本的专用会话密钥。 |
| `PROBE_KEY_NOT_ENROLLED`、`PROBE_GRANT_EXPIRED`、`NO_ACTIVE_PROBE_GRANT` | 核对原 Key 对应 Agent 的独立批准记录和有效期。 |
| `UNBOUND_OR_EXPIRED`、401、403 | 检查原凭证是否撤销或过期、空间与原权限是否匹配。 |
| `SUBMITTER_ACCOUNT_MISMATCH`、`SESSION_INVALID` | 核对本机账号、标签、Cookie 是否存在和登录态有效期。 |
| `PROBE_SESSION_INVALID`、`PROBE_ENROLLMENT_REVOKED` | 先查在途单、服务密钥和当前授权，禁止自动重发。 |

Edge 用原 Key 向 `POST /api/v1/judge/probe-session` 提交 `kind=probe`、`account_fingerprint`、可选 `label` 与布尔值 `receipt_only`。接口拒绝额外字段，响应禁止缓存。服务端签发的 `ajp_` 会话只保存在进程内，至多 600 秒，受两层策略有效期及原凭证实时检查约束。原 Key 不直接用于提测操作。短期会话仅可查本节点绑定、注册、心跳、领取、本单材料下载、确认和回报，不能调用 MCP、普通快照下载、主号或换票接口。注册及心跳不占用提测额度，重复注册不重置服务端用量，默认新节点每日 50 次且受现有预算及冷却约束。

## 停用、轮换与在途对账

- 正常停用时先停止新任务并关闭探针开关，保留原授权、账号和密钥直至对账完毕。已获最终许可的发送不能撤回。已领取的原单可用原身份回报，过期时可换取 `receipt_only=true` 的仅回报会话。不得用它领取、下载或确认。确认失败或回执未知时先核对同一任务和提交编号。
- 延长同一授权的有效期不改变领取关联，旧会话仍按原短期限失效。更换审批 ID、节点、账号或移除授权会阻止原绑定继续操作。撤销原 Key 也会阻断在途回报。紧急停用后由维护者核账。
- 轮换服务密钥会使现有短期会话失效，原 Key 在授权仍有效时可重新换票。不要为恢复服务放宽账号绑定、材料终检或一次性确认。回滚旧服务前先清理新增策略字段，恢复原专用令牌配置。
