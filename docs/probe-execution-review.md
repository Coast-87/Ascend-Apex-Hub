# 探针执行与逐问验收（H07～H09）

[任务与预算](probe-protocol.md) · [研究账本](research.md) · [协议实现](../app/platform/probe_protocol.py) · [合成联合测试](../tests/test_probe_joint.py)

## 协议选择和兼容

| 客户端 | 旧服务 | 本版服务 |
|---|---|---|
| 原网页、REST、MCP，无 V2 字段 | 原协议 | 仍使用 V1。成功回报进入待审，保留旧状态与响应字段 |
| Edge 或独立 Runner 的 argv 数组 | 原协议 | 原 probe-work、claim-probe、report-probe，不能接管 PROBE_V2 |
| Edge 或独立 Runner 的 V2 对象 | 缺协商端点，停止该执行，不重试成 V1 | 仅获取本主体的已授权设备工作。能力或材料不匹配时保持等待 |
| 研究查询 | 只使用服务端已声明的能力 | 原 15 个 wf_* 工具。wf_query_probes 的 review、research、protocol_task_id 互斥，均不续租 |

两种 Runner 入口共用 [read_adapters 和 run_one](../clients/apex_probe_runner.py)。独立进程用 `--config`，Edge 用 `--role probe --probe-adapters`。命令必须由可信本地配置给出，服务器只传数据。以下路径为示意，安装前替换成本机已审查的程序。

```json
{
  "demo": {
    "shape_bisect": ["/opt/approved/legacy"],
    "custom": {
      "protocol_version":"2","evidence_version":"1","argv":["/opt/approved/measurement"],
      "problem_types":["P1","P2"],"capabilities":["trace"],"materials":["fixture"],
      "routes":["offline"],"environments":["sim"]
    }
  }
}
```

V1 输入固定为 task_id、probe_id、op_slug、probe_kind、target_signature、goal、hypothesis、abort_rule。输出仅允许 score、vis_times、est_hid、node_noise_tag、raw_metrics、conclusion、facts。至少有得分、隐藏估算、时延或事实之一。非有限数、额外字段、超时或空证据按失败记录。V2 的区间、未知和逐项验收在协议和研究查询中保留，旧工具不合成缺失分数。

V2 显式流程如下。

1. 通过原协议保存计划，维护者授权，指定主体先申请额度。MCP 的 wf_reserve_probe 可显式传 protocol 执行 preview、save 或 request，外层题目、签名必须相同，禁止混用旧强制标记。
2. POST /api/v1/command-center/probe-protocol/offers 传配置中的协商字段，去掉 argv，加 op_slug、probe_kind。没有匹配时返回 waiting_compatible_runner。只列出分配给当前主体的设备预留，材料只传引用。
3. POST 同前缀 /pickup 追加 task_id、revision、attempt_id、offer。服务重新验证计划、授权、能力、环境、预留和报价摘要。只有领取成功且内容未变才调用本地命令。输入含 scope、plan、questions、request_id、attempt_id、purpose、variant、baseline 和版本字段。无授权正文。
4. 程序返回下例 JSON。Runner 绑定任务、尝试和来源引用，向 /report 回报。可重试同一份回报，不能再启动命令。数据库在单个事务内结算并保存观测。本地命令超时、领取内容不符或观测校验失败时，Runner 用原预约回报失败。服务端明确返回 422 或观测校验类 409 时，也使用同一回执回报失败。传输超时或回执冲突时不得改写结果。领取后失联且无法确认状态时，租约进入待核，核对原尝试后再处理。

```json
{"evidence_version":"1","observations":[{"observation_id":"obs-1","question_ids":["rank"],"measured_at":"2023-01-01T00:00:00Z","value":3,"unit":"axes","version":"A","window":"warm","hit":"yes"}]}
```

历史入口按来源核对。report-direct 可显式给 --probe-id。V1 缺 ID 时只恢复本人唯一在途、同题同类型同目标同环境的预约。无预约的历史补录须维护者授权，保留来源标记，不占用他人预约。report-local 校验运行、身份、回执和用途。已知诊断工作不能转为主号评测。空补丁不会触发旧模板。V2 external_measurement 保持关闭。H10 已接入[材料保护](material-policy.md)。旧 Judge 派发、账号权限及 report-local 约束以该文为准。

## 逐问验收

执行完成只记录观测。V1 由维护者用原 verify 接口核对绑定证据。模型建议留在工单，自由文本、心跳、候选入队、过期及同名签名均不能自动生成已验事实。新探针回报不自动修改权重、空间图、封桶或撤销暂停。

V2 先登记 observation 和 claim_record。每个主张每个版本由维护者提交一次 review_claim。下例与测试里的合成问题对应。dry_run 为 true 时只检查，不写决定或研究记录。采用同一请求并去掉 dry_run 可以执行验收。

```json
{"action":"review_claim","protocol_version":"2","task_id":"80fcd21d-5c65-476e-9748-702eae07ab2f",
 "revision":1,"question_id":"rank","claim_id":"rank","claim_revision":1,
 "acceptance":"accepted","verdict":"confirmed","grade":"B","value_state":"VALUE",
 "details":{"attribute":"rank"},"reason":"两种可行解在维数上相同",
 "solutions":[{"rank":"3","width":"2"},{"rank":"3","width":"4"}],"dry_run":true}
```

| 问题 | details 必填 | 验收依据 |
|---|---|---|
| P1 | attribute | 属性与问题一致。推导与直接读数不一致时提供 derivation，有限解逐一验证 |
| P2 | denominator、overlap | 正整数分母与交叠说明 |
| P3 | rule、residual | 规则版本与未解释余差 |
| P4 | direction、control_hit | 方向和实际命中对照 |
| P5 | perturbation、sensitivity | 扰动及敏感边界 |
| P6 | repeats、device、window、drift | 至少两次、窗口一致、设备和漂移说明 |

执行、有效性、判决和验收分别返回。六项检查覆盖来源、范围、命中、可比性、可识别性、充分性。结构检查不能证明解释文字真实，维护者须回看证据。solutions 是申报的可行集，relaxed_solutions 是放宽误差后的集合。空集、缺属性、分歧不得确认。range 需 interval，conditional 仅可部分验收。失败尝试可给 failure_attempt，解释不可识别后接受为 unknown，不增加 confirmed。A级直接证据的每条读数都须与已归档适配器报告匹配。相同回执只接受原观测重放，不能事后添加读数。

GET /api/v1/command-center/probe-protocol/{task_id} 的 review 返回 resolved、confirmed、remaining 与父任务状态。只有已处理全部问题才结案，仍未确认的属性单列。重复决定原样返回，冲突决定拒绝。更正追加 claim_revision，撤回用 acceptance=withdrawn 并注明原因。只有当前已确认、未失效且另获 allow_reuse 的结论可复用。

## 研究与估分

- 验收决定和研究投影共用一次事务。任务、观测和主张修订生成稳定 ID。保留原始观测、反证、依赖及条件。撤回与更正走同一个 ResearchEntry 依赖图。依赖按登记主张时可见的上游版本绑定。上游更正后，旧主张须经修订重审才能采用新版本。
- A13 沿用原 handoff 入口。单问仍用 question_id，多问可用 summary.question_ids。多问结论逐条给 question_id，观测提供 question_ids。身份不清、跨问误引或缺依赖进入隔离。report.md 与复现文件只保留脱敏引用。先 dry_run，后正式导入，重复导入零新增。
- 确认部署已配置平台、赛事和题目后，维护者可在 snapshot 的 data 提供 judge_submission_id（内部行 UUID）、testset_id、rule_id，且 depends_on 包含规则条目。服务核对派发账、账号类型、执行用途、版本实体、回执、时序和题目，从账本读取实分及 TBest。不得手填得分或版本覆盖来源。无可信派发链的历史快照仅用于回放。
- 事前预测反馈须有两份原生可比回执，诊断回执不进入普通反馈，恢复单独记录。无绑定、已撤回、同版、跨规则、TBest 不同或时间泄露时停止相关计算。历史回放与原生来源分列。使用原有计分、校准与误差门槛，不自动更新估分器。

验收入口为 `uv run --locked python -m pytest -q tests/test_probe_joint.py tests/test_probe_protocol.py tests/test_research.py`。需要与项目一致的隔离 PostgreSQL 管理员及非属主 API 连接。合成测试使用临时本地命令和模拟回执，不访问任何提测账号。
