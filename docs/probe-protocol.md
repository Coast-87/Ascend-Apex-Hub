# 探针任务、领取与对账（H04～H06）

[Skill 接入](probe-skill.md) · [类型定义](../app/platform/probe_protocol.py) · [事务服务](../app/platform/probe_plans.py) · [旧队列与预算](../app/platform/probe_budget.py) · [合成回归](../tests/test_probe_protocol.py)

## 客户端与存储

沿用 Command Center 的认证、空间和事务。新增 POST /api/v1/command-center/probe-protocol，使用 Contributor 身份，写入要求 proposals:write。维护操作另查 maintainer:write。GET /api/v1/command-center/probe-protocol/{task_id} 使用 Reader 身份。创建者和维护者可回看全部修订，当前获准主体只读有效授权对应的修订。空间来自认证上下文。材料、账号及授权只存引用，勿填令牌或源码。

| V1 来源 | V2 位置 | 兼容处理 |
|---|---|---|
| CommandCenterTask.id、task_kind、goal、abort_rule | command_task_id、brief 同名字段 | 老任务原样保留。新 task_id 为调用方 UUID，服务创建关联的 PROBE_V2 工单，旧 ack、派发与热指令不领取它 |
| op_slug、target_path、target_signature | brief.scope.op_slug、brief.target_signature | 平台、赛事和题目必须补齐，旧目标签名仅用于查候选 |
| probe_kind | brief.probe_kind | 保留六种旧枚举。每个问题的 P1～P6 独立指定 |
| hypothesis、环境、对照 | plan.hypothesis、environment、control、window、material_ref | 缺环境或材料可以存草稿，不能发起测量。旧记录不自动补不存在的字段 |
| 测量材料与用途 | plan.gate_snapshot_id、plan.account_purpose | 所有 P1～P6 测量均须绑定本空间、本算子的快照与用途。`material_ref` 用于匹配适配器、复用问题和执行判重，不能证明材料类别。缺项可存草稿，禁止授权。预约、领取和续租均复查原审批和当前制品摘要，旧许可缺少门控证据时须新建修订并重新审批。 |
| probe_id、run_id、submission_row_id、外部回执 | 旧关联原样保留。V2 用 request_id、attempt_id、observation_id、source 区分 | Judge 使用内部队列行 UUID 记一次尝试。无本地执行的历史资料只登记来源 |
| result、旧事实或报告 | observation、claim_record 与各自引用 | 不从自由文本自动发布。主张逐条修订，维护者按[逐问验收流程](probe-execution-review.md)决定并写入研究账本 |

### 预览示例

以下为合成数据。改 action 为 save 可以保存。preview 不写库。顶层 revision 必须与计划一致，修订 2 起要给 parent_revision。保存后的 brief 和 plan_id 固定，只有创建者能顺序改版。每次改版都需要新授权引用。

```json
{
  "protocol_version": "2", "action": "preview",
  "task_id": "80fcd21d-5c65-476e-9748-702eae07ab2f", "revision": 1,
  "brief": {
    "scope": {"platform": "sample", "competition_id": "demo", "problem_id": "p1", "op_slug": "demo"},
    "task_kind": "COLLECT_EVIDENCE", "probe_kind": "custom", "target_signature": "panel",
    "goal": "复查可比记录", "baseline": "A", "abort_rule": "证据不足即停",
    "acceptance_rule": "给出原始引用", "deadline": "2030-02-05T00:00:00Z", "task_limit": 0,
    "questions": [
      {"question_id": "q1", "problem_type": "P1", "subject": "panel", "attribute": "rank", "condition": "small", "decision": "核对维数"},
      {"question_id": "q2", "problem_type": "P1", "subject": "panel", "attribute": "dtype", "condition": "small", "decision": "保留未知"}
    ]
  },
  "plan": {
    "plan_id": "p1", "revision": 1, "skill_version": "1.0.0", "execution_mode": "review_only",
    "hypothesis": "同环境可比", "observable": "trace", "control": "same", "error_requirement": "exact",
    "expected_cost": 0, "environment": "sim", "window": "warm", "material_ref": "fixture"
  }
}
```

保存后可发下列只读研究请求。服务登记请求与原答复，返回 research.known 和 remaining，不申请设备。

```json
{"protocol_version":"2","action":"request","task_id":"80fcd21d-5c65-476e-9748-702eae07ab2f","revision":1,"request_id":"review-01","question_ids":["q1","q2"],"variant":"A"}
```

主号诊断提交 `POST /api/v1/probe-governance/main-diagnostic/submit` 接受单一变更来源。需要同时修改多个文件时，请合成一份 `diff_patch` 或使用一组 `file_overrides`。两项同时非空将返回 422 `MIXED_DIAGNOSTIC_INPUTS`，不占用授权。服务端会回放待保存的补丁，核对制品摘要后才登记诊断。只读评估接口保持原有输入兼容性。

派发时如已配置最优主线快照，必须能从本题、本空间的主线版本及其父链还原它。基包摘要缺失、损坏或归属不符时取消派发并记录审计，不能用其他近期版本替代。

## 来源与执行边界

| 来源 | 判定 | 角色与效果 |
|---|---|---|
| 人工或经认证的 HTTP 客户端 | V2 显式 execution_mode，预览只报缺项 | review_only、plan_only、local_analysis、historical_import 由 analyst 复核，历史观测写入仅限维护者。verification 由 verifier 复核 |
| 设备请求 | device_measurement 需 permit 指定 actor_id、runner、能力集、账户、期限、变体、用途和限额 | 只有匹配的主体能申请、领取和续租。服务登记租约，不直接调用设备 |
| 外部请求 | external_measurement 对应 submitter | [H10 材料保护](material-policy.md)拒绝新增外部授权和执行。旧队列保留，领取暂停 |
| Commander、会议和模型建议 | REQUEST_PROBE 等待审批。建议文本不授权执行 | 会议提议不直接启动测量，模型预览无派发，旧显式工单按既有审批与领取处理 |
| Supervisor、后台停滞 | COLLECT_EVIDENCE | 只读复核，不自动续派。历史停滞指令也受约束 |
| 旧手工、MCP、worker、Coder | 仅按已知 task_kind 映射。probe、REQUEST_PROBE 及旧探针枚举走旧探针交接。未知类型待核 | Coder 只接独立开发工单，implementation 计划本身不授予开发任务。原 RUN_EXPERIMENT 等仍走开发链 |

字段错误返回 422，授权不足返回 403，跨空间和不可见记录返回 404，状态或额度冲突返回 409。典型原因包括 CAPABILITY_MISMATCH、ACTOR_NOT_AUTHORIZED、PERMIT_EXPIRED、PLAN_STOPPED、SUPERSEDED_PLAN、REQUEST_ID_CONFLICT 和 HARD_BUDGET_EXHAUSTED。stop 可指定 revoked、achieved、indistinguishable 或 cancelled。撤销许可后可重新修订，其他停止原因结束工单。已有尝试允许按原主体和原引用对账。

## 如何判重和计费

1. 同一空间和主体下 request_id 标识同一个请求。原报文重传得到原答复，异内容冲突。历史答复中的 RESERVED 不会恢复已终止的租约，必须独立 claim。
2. execution_key 以版本标签、空间、题目范围、基线、旧探针类型、目标签名、执行模式、环境、窗口、材料、可观测量、对照和变体计算。不同问题标签、任务 ID 和重试用途不会制造新的并发执行。相同在途工作返回 IN_FLIGHT_WAIT。
3. question_key 按空间、题目范围、基线、目标签名、可观测量、去 ID 后的问题内容、窗口、环境、材料、对照和误差要求计算。只有维护者验收确认后对指定 claim_revision 显式 allow_reuse、说明原因和有效期才可跨任务引用。要求条件一致、命中、有值、版本与窗口匹配、无反证或未核依赖。withdraw_reuse、新主张版本或到期使其停止参与新查询。原请求重放仍保留历史快照。
4. DUPLICATE_REUSED 分 covered 与 partial。仅返回获准结论及来源引用，剩余问题交人决定。只读无命中返回 PROCEED 和 executable=false。实际新增尝试才会返回 RESERVED。force 仅在明确允许时越过软限额，不能改写授权或硬限额。

空间、账号和算子按 UTC 日计，任务跨版本累计，计划按修订累计。每个作用域每天首次绑定共享限额，冲突报 INCONSISTENT_SHARED_LIMIT。单位 attempt。额度以适用层最小剩余值为准。用途 primary、baseline、grey、retry、restore 各次实际尝试各占一个单位。跨日仍在途的尝试继续占用额度。空间事务锁覆盖重查、预留与写入，另有数据库在途唯一索引和回执唯一约束。

| 变化 | 条件 | 额度 |
|---|---|---|
| request → reserved | 可比证据不足且许可有效 | 预留一次，最多 15 分钟，截止于许可到期或 UTC 换日 |
| reserved → claimed，renew | 原主体、当前修订、许可和任务仍有效 | 同一份额度，不重复扣减 |
| reserved → released | 尚未领取即到期、撤销或明确未发 | 释放 |
| claimed → uncertain | 超时、改版、撤销或发送状态不明 | 冻结，不自动再派 |
| claimed 或 uncertain → consumed | 原尝试及唯一回执，允许迟到 | 预留转为实耗，同回执重报不再计 |
| claimed 或 uncertain → released | 维护者提交明确未发依据 | 释放，不能再领用原尝试 |

旧 Judge 的配对、补测、恢复、重试都在 poll 出队时检查共享额度。账号引用为对应 JudgeSubmitter UUID。未绑定 V2 的旧单沿用既有账号上限，不虚构计划授权。全局或账号耗尽时返回空，某算子耗尽时跳过该算子。超时或发送错误且没有回执时保持 dispatched 并标 PENDING_RECONCILIATION。可补报原回执，确认未发由维护者 POST /api/v1/command-center/probe-protocol/reconcile/{submission_id}/unsent，路径用队列行 UUID，正文如 `{"evidence_ref":"audit/check-1"}`。旧预约 TTL 只清尚未发出且没有关联运行的预约。

## 迁移与复现

先在隔离 PostgreSQL 上执行 `uv run --locked alembic upgrade head` 和 `uv run --locked alembic check`。0037 在 0036 之上增加 probe_events 和 probe_attempts，按现有 API 角色和空间启用行级隔离。事件只追加，尝试只准更新状态、租约和回执键。已有业务表不重写。回退时先停新增并对账、归档流水，再切回兼容服务。仅在可丢弃库验证 downgrade 0036_research_entries，降级会删除两张新表。

按原测试环境设置 APEX_TEST_DB_URL 和非属主 APEX_TEST_API_DB_URL，执行 `uv run --locked python -m pytest -q tests/test_probe_protocol.py`。并发用例同时发出两个同目标请求或争用最后一个单位，分别检查单一有效尝试和额度冲突。另测迟到回执、跨日、撤销、旧队列及历史部分覆盖。无需连接真实平台。
