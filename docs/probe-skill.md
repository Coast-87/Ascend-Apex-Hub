# 独立探针 Skill 接入与回退

[入口](../skills/ascend-apex-probe/SKILL.md) · [方法登记](../skills/ascend-apex-probe/references/method_review.md) · [职责](../skills/ascend-apex-probe/references/hub.md) · [交接示例](../skills/ascend-apex-probe/references/example/report.md) · [研究与计分](research.md)

本包用于查证和交接。指挥侧定义待决策问题、授权范围和停止条件，分析侧核对历史、可比性、误差和反例。能据历史回答时新增测量为零。P4 可行性与 P5 敏感性需要真实实现时，由获准的算子开发者提供对照。安装、读文档、预演、预约均不授予执行、提测或发布权限。

## 安装和验收

使用原有 Hub 配置和 Reader 身份。手动同步只写独立、可写的目标目录，默认放在 `~/.gemini/config/skills/ascend-apex-probe`。以下示例显式指定另一个目录。不要将目标设为主战包或个人资料目录。

```sh
python clients/apex_edge.py sync-skill --bundle probe --target ./probe-copy --if-needed
cd probe-copy
python -B -m unittest discover -s tests
python -B scripts/handoff.py references/example
```

最后一条命令从合成输入生成研究导入的预演 JSON，含 rank 已确认、dtype 未测。脚本不发请求，正式入库仍由原研究接口校验。使用 Python 3.10 以上运行离线脚本，无需 Hub、私有 CLI 或设备。只读介质可直接读资料并用 `-B` 运行。离线时复用此前核验的本地包，不能据同步失败断言缓存为最新。缺件或版本无法核实时停止依赖该包的新任务。

| 入口或组合 | 行为 |
|---|---|
| 旧客户端 + 新 Hub | 原 core、overlay、contest-kit 资源和工具名不变。thin 1.0.0 在最低版本允许时领取仍回 OK。高于本机的最低要求仍须升级 |
| 新客户端 + 旧 Hub | 原默认同步不变。明确请求 probe 时若资源缺失，保留旧安装，不改用其他包 |
| 新客户端 + 新 Hub | probe 1.0.0 独立安装。thin 1.1.0、contest kit 2.6.0 提供配套引导。独立读包不要求同时安装两者 |
| 已有服务或执行程序 | `sync-skill` 默认 core，原后台 skill-sync 仍同步主战包。程序不解析 Markdown 领取任务。旧执行器与租约保持原协议 |
| MCP | `apex://skill/probe.md` 提供带版本的入口文本。完整参考资料走 ZIP。另有 core.md、contest-kit.md、overlay.md |

HTTP 入口为 `GET /api/v1/skills/probe.md`、`GET /api/v1/skills/probe/manifest` 和 `GET /api/v1/skills/probe.zip`。镜像沿用 Dockerfile 的 `COPY skills ./skills` 和 .dockerignore 的 skills 例外。服务端按明确文件清单构建，缓存、私有文件和已退役模板不随目录一起发布。原 Gemini 白名单、主战包 .txt 还原及摘要算法保持原样。

清单节选如下，摘要为占位符，真实响应含 22 项完整列表。

```json
{
  "name":"ascend-apex-probe","version":"1.0.0","file_count":22,
  "min_protocol":1,"required_capabilities":["probe-bundle-v1"],
  "handoff_protocol":"1","min_python":"3.10",
  "companion_min_versions":{"ascend-apex-thin":"1.1.0","ascendc-op-contest-kit":"2.6.0"},
  "files":["SKILL.md","..."],"file_sha256":{"SKILL.md":"…"},
  "sha256":"…","zip_sha256":"…","signature_ed25519":null,"key_id":null
}
```

- 服务端沿用 `APEX_SNAPSHOT_SIGNING_KEY`。签名覆盖除 signature_ed25519 和 key_id 外的完整清单，键排序、紧凑 JSON。Edge 通过原 `--pubkey-b64` 或 `APEX_SKILL_PUBKEY_B64` 验签。已配公钥时缺签、错签均停止。无公钥时只核完整性，输出 signature_verified=false，无法认证来源。
- 目录摘要按相对路径的 POSIX 字符串顺序累加 UTF-8 路径、零字节、文件内容、零字节。另核 ZIP、成员清单、文件散列、路径、大小、协议和能力。禁止越界、重复名、链接或覆盖私有改动。相同内容、逐项摘要及版本匹配时，`--if-needed` 省去 ZIP 下载。
- 所有新文件先写同盘临时目录。通过校验后移走旧目录，再整体切换。切换失败尝试恢复原目录。两次改名之间进程被强制终止时可能留下同级 `.probe-stage-*.previous`，应核对目录摘要再恢复，不能把空目录当作安装成功。主动回退请让服务端恢复已验证发布，在独立目标重验后切回。保留上个版本和凭据边界。

## 指令来源与旧库升级

以“停滞后能否从现有记录确认属性”为例。所有角色均可答未知，列出需要的区分证据，缺授权时零新增。硬门禁与实际身份、授权优先。默认或自定义系统提示叠加统一复核约束，其后是角色输出格式与本次任务范围。历史对话和旧记录只供比对。规则不得扩大授权。

| 来源 | 生效内容与冲突处置 |
|---|---|
| thin、contest kit、账本 | 查历史，信息问题读本包。原分档、单变量、熔断、审批、候选和账本判定不变。本地计数不能推断剩余额度 |
| Commander、督察、分析师 | 三套内置模板分别允许未决假设、先复核再换班、按属性报告未知。原 JSON 字段保留，允许空数组。PRE_MAIN_REVIEW 将缺口记入 diagnosis |
| 对话、会议、停滞建议、Web 问句 | 先查同范围资料，停滞不授予测量权限。历史指令不作为新请求。仅复核时要求预览数组为空 |
| 已启用个人配置和旧默认值 | 同角色、同指纹的旧正文在读取时解析为新默认。无冲突定制保留并追加约束。命中已知冲突时返回 409 PROBE_PROMPT_REVIEW，保留原文供维护者审查 |
| STABLE、CANARY、回退 | 含已知冲突的规则或已渲染文本返回 409 PROBE_OVERLAY_REVIEW。不改签名内容，需重新发布或回退至无冲突版本 |
| 自动归纳 | 只用同空间、同题、关联完成且非噪声观测的旧标签作引用。排除 deprecated、分析师摘要、未关联条目。旧结论正文不送入提炼，历史指令只保留已完成项的引用。仅有探针时不生成规则。候选关联对应题目的已结算实验，进入 NEEDS_REVIEW |

维护者可对当前空间调用 `POST /api/v1/commander/templates/probe-review`。先发送 `{"dry_run":true}`。核对 items 的对象类型、ID、原/新指纹、冲突标记和处理动作。预演不返回其他用户的完整提示。对 review_custom 在已有模板或配置界面比较原文，不批量覆盖。需要写入时发送 `{"dry_run":false,"expected_digest":"预演返回的64位摘要"}`。仅 replace_default 会更新。只处理整份匹配的内置模板，个人配置只替换匹配其角色的原厂正文。并发改动返回 409 PROMPT_PREVIEW_CHANGED。变更和活动记录同事务提交。旧对话不改写。

旧指纹见 [probe_guidance.py](../app/platform/probe_guidance.py) 的 LEGACY。模板按标题、说明和内容三元组计算，个人配置只算正文。新指纹由当前默认值计算。升级前应按原权限备份当前空间配置，回退时核对升级后指纹，只恢复本次更新且之后未编辑的条目。预演不等于已升级。

任务保存、只读复核、主体授权、在途防重和费用对账见[探针任务协议](probe-protocol.md)。旧客户端继续使用现有工单与 Judge 接口，标题或停滞不触发新测量。按[材料保护](material-policy.md)关闭 external_measurement 和旧提测派发。逐问验收、适配器兼容和研究反馈见[执行与验收](probe-execution-review.md)。定制提示词的冲突检查只能识别已知表达。

## 来源处置

| 编号 | 来源文件 | 新包去向 |
|---|---|---|
| 01 | SKILL.md | 重写角色、目标、停止条件和参考入口 |
| 02 | references/method_review.md | 保留实现与问题分类、状态和反例 |
| 03 | references/attribute_review.md | 保留字段范围和证据等级 |
| 04 | references/batch_bisection.md | 保留联合、部分共识、误差与成本 |
| 05 | references/math_and_pitfalls.md | 明确计分假设和不可识别项 |
| 06 | references/handoff.md | 交接、修订与验收要求 |
| 07 | references/probe_templates.md | 退役，不分发或回退引用 |
| 08 | scripts/attribute_review.py | 通用离线对照 |
| 09 | scripts/probe_math.py | 移除固定算子条件，保留可选参数 |
| 10 | scripts/check_score.py | 只读本地数据，规则须显式选择 |
| 11 | tests/test_attribute_review.py | 合成属性与误差对照 |
| 12 | tests/test_handoff.py | 合成交接预检 |
| 13 | tests/test_method_review.py | 方法与可比性边界 |
| 14 | tests/test_probe_math.py | 数学与联合判读回归 |
| 15 | 历史示例 report.md | example/report.md 合成报告 |
| 16 | 历史示例 summary.json | example/summary.json 演示题目与来源 |
| 17 | 历史示例 conclusions.csv | example/conclusions.csv 演示部分确认 |
| 18 | 历史示例 observations.csv | example/observations.csv 演示匿名观测 |
| 19 | 历史示例 relations.csv | example/relations.csv 演示关联 |
| 20 | 历史示例 costs.csv | example/costs.csv 演示零新增 |
| 21 | 历史示例 reproduce.md | example/reproduce.md 离线复算 |

另加 references/hub.md 与 scripts/handoff.py。原始示例、私有路径、账号和优化代码均不随包分发。回归入口为 `tests/test_probe_skill.py`、`tests/test_hub_integration.py` 和独立包的 tests 目录。
