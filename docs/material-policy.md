# 私有空间与提测通道授权

Hub 从部署方挂载的私有策略文件读取材料权限。数据库的用户角色、Agent 范围、空间成员身份与单题源码授权仍分别生效。**主号和探针号提测默认关闭。**

## 身份登记

1. 同届各批共用私有空间和战队身份。空环境先建立私有空间和初始队长账号。先在策略中登记队长的用户 UUID，确保登录后能访问工作台。
2. 队员通过 Web 邀请加入战队后，部署方仍需在该空间单独登记其用户 UUID。创建个人令牌后，通过「复制 Agent UUID」取得登记编号并单独授权。只将 UUID 提供给部署方，令牌由本人保管。邀请链接、加入战队和创建令牌均不会自动授予材料权限。
3. 网页会话按用户 UUID 匹配。CLI 与 MCP 按 Agent UUID 匹配。使用 [Gemini OAuth](mcp-oauth.md) 时，用户和所委托的 Agent 都应有有效的 `internal` 授权。个人令牌的权限范围不得超出用户角色。
4. 读取主力源码或导出留证包时，Hub 还会检查提交负责人身份或本题源码授权。队长在「设置与审计」按批次、题目和题版授权协作者。换批或换版后单独登记授权。持有写锁本身不赋予历史源码读取权限。

| 策略角色 | 生效范围 |
| --- | --- |
| `internal` | 在已有角色与凭据范围内使用私有工作台、REST 和 MCP。实提还需对应通道的专用凭据 |
| `information` | 持有 `knowledge:read` 时可访问已核准且未过期的 `GET /api/v1/material/public-summary`，仅返回分数和数量 |
| `main_review` | 为兼容旧配置保留。旧 `reviews` 条目不授予源码或快照读取权，也不能发起提测 |
| `submitter` | 作为本机 CLI 的独立提测凭据，绑定一种用途和一个平台账号。不提供通用工作台、源码下载或 MCP 权限 |

## 私有挂载

在 API 进程设置 `APEX_MATERIAL_POLICY_FILE`，指向只读挂载目录中的 JSON 文件。使用私有 Compose override，确保容器运行用户可读，避免把真实配置写入仓库、镜像或日志。文件须为普通文件，大小不超过 1 MiB，禁止符号链接及组或其他用户可写权限。建议由专用用户持有并设置为 `0600`。

每次变更同时更新 `revision`，原子替换完整文件。策略仅存授权引用、有效期、受限的账号元数据和可选的公开摘要。不得填入口令、原始令牌、Cookie 或源码。反向代理和应用日志均应排除认证头、`X-Apex-Judge-Token`、请求正文及 OAuth 授权查询串。

下面是合成配置，顶层键为私有空间 UUID。`subjects` 中前两个键分别示意网页用户和其独立的个人 Agent，第三个是探针专用 Agent。正式使用时替换全部 UUID、有效期及账号指纹。示例保持两个通道关闭。

```json
{
  "00000000-0000-4000-8000-000000000001": {
    "revision": "00000000-0000-4000-8000-000000000002",
    "judge_channels": {"probe": false, "main": false},
    "subjects": {
      "00000000-0000-4000-8000-000000000003": {
        "role": "internal",
        "approval_id": "00000000-0000-4000-8000-000000000004",
        "expires_at": "2030-01-01T00:00:00Z"
      },
      "00000000-0000-4000-8000-000000000005": {
        "role": "internal",
        "approval_id": "00000000-0000-4000-8000-000000000006",
        "expires_at": "2030-01-01T00:00:00Z"
      },
      "00000000-0000-4000-8000-000000000020": {
        "role": "submitter",
        "approval_id": "00000000-0000-4000-8000-000000000021",
        "expires_at": "2030-01-01T00:00:00Z",
        "submitter": {
          "kind": "probe",
          "label": "local-probe-1",
          "account_fingerprint": "0123456789abcdef"
        }
      }
    },
    "summary": {
      "approval_id": "00000000-0000-4000-8000-000000000011",
      "expires_at": "2030-01-01T00:00:00Z",
      "public_score": 80.3,
      "public_count": 5
    }
  }
}
```

<a id="judge-channels"></a>
## 提测通道与账号绑定

**主号与探针号严禁混用账号、会话文件、专用令牌或代码目录。** 建议使用独立系统用户。主号会话默认为 `~/.cannjudge/session.json`，探针会话默认为 `~/.cannjudge/probe_session.json`。在对应的可信本机读取账号 ID 的 SHA-256 前 16 个十六进制字符。下例只打印探针号指纹，计算主号指纹时改用主号文件。

```bash
python3 - ~/.cannjudge/probe_session.json <<'PY'
import hashlib, json, pathlib, sys
session = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
uid = str(session.get("user_id") or session.get("uid") or "").strip()
if not uid:
    raise SystemExit("会话缺少账号 ID")
print(hashlib.sha256(uid.encode()).hexdigest()[:16])
PY
```

指纹用于核对本地账号声明，无法独立证明 Cookie 归属。只在可信提测机上使用 [CLI 与浏览器插件](submission.md)，禁止将会话文件上传至 Hub。

- **探针号**需要独立的 `submitter` 令牌和 `proposals:write` 权限。登记 `kind=probe`，确认独立探针壳、预约和查重策略就绪后，部署方可开启 `judge_channels.probe`。
- **主号**另配专用令牌，需同时具有 `proposals:write` 和 `maintainer:write`。新增 `kind=main` 的绑定，分别填写审批记录、有效期、唯一标签和另一个平台账号指纹。核对主线写锁、黄金基线、预留额度和截榜保护后再独立启用 `judge_channels.main`。
- 两个开关仅接受布尔值。同一空间不能复用标签或指纹。请勿把提测专用凭据登记为 `internal`。本机进程使用内部身份执行工作流，实提时额外传递本通道专用凭据。
- 工作台通道状态 `enabled` 表示策略已允许该通道，且至少存在一条尚未过期的对应授权。实际提测还会检查令牌有效性、账号指纹、写锁或探针预约、父版、配额、材料与审批说明。Cookie 余量以本机最新同步为准。

## 变更与故障处理

停用时先停止对应本机提测进程，核对在途流水，再关闭通道。关闭开关不能撤回已发出的发送许可。原 Agent 仍可按原预扣记录补报已有平台回执。确认未收单或需重放回执时按[中断核账](submission.md#5-中断核账)处理。凭据泄漏时立即撤销并由维护者核查在途记录。

| 错误 | 检查项 |
| --- | --- |
| `MATERIAL_POLICY_REQUIRED` | API 进程是否配置了私有策略文件 |
| `POLICY_UNAVAILABLE` | 挂载、读取权限、重复键、空间 UUID、字段格式与文件大小 |
| `UNBOUND_OR_EXPIRED` | 当前用户或 Agent 的独立授权及到期时间 |
| `EXTERNAL_GATE_DISABLED` | 对应空间的通道开关和未过期的绑定 |
| `SUBMITTER_IDENTITY_MISMATCH` | 专用令牌、用途、权限范围及本机登录的平台账号 |
| `SOURCE_FORBIDDEN` | 当前账号是否为提交负责人或已有该题授权 |

[策略实现](../app/platform/material_policy.py) · [提测入口](../app/platform/submission.py) · [隔离及回执演练](../tests/test_submission.py)
