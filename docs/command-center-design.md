# 总指挥中心总设计方案

## 1. 目标

本方案将现有的“异常扫描、工单、模型诊断、指令注入”演进为一个全局督战系统。

系统只保留一个逻辑上的总指挥 Agent。总指挥拥有全局战局视图，下面由按题目隔离的监督 Agent 和探针执行链路协作。用户通过独立对话窗口和总指挥交互，聊天中的建议与正式任务共享同一份状态。

核心要求如下。

- 用户明确指定题目后，任务严格锁定该题，禁止自动改派到其他题。
- 总指挥负责方向、优先级、跨题资源和高价值纠偏。
- 监督 Agent 负责单题进展、实验编排、短报告和本题验收。
- 探针 Agent 负责事实采集、结果去噪和共享事实沉淀。
- 确定性治理模块继续负责租约、版本、提测、门禁、晋升和回滚。
- 用户始终能够看到总指挥、监督 Agent、探针 Agent 和任务的工作状态。

## 2. 目标层级

```text
用户
  |
  +-- 总指挥 Agent
  |     +-- 全局战局状态
  |     +-- 单题焦点上下文
  |     +-- 用户对话线程
  |     +-- 全局方向和资源指令
  |
  +-- 每道题的监督 Agent
  |     +-- 单题实验和任务队列
  |     +-- 本题报告和验收
  |
  +-- 探针分析 Agent
  |     +-- 探针事实解释
  |     +-- 噪声和证据判断
  |
  +-- 探针执行器与确定性治理
        +-- 预约、派发、回流、验收、回滚
```

总指挥和监督 Agent 是决策模块。探针执行器和工作流模块是执行适配器。模型不能绕过确定性治理模块直接写入工作流状态。

## 3. 关键模块

建议新增深模块 `app/platform/command_center/`，对外提供少量接口，内部隐藏状态归并、上下文编译、任务校验、对话调度和验收逻辑。

```text
app/platform/command_center/
├── models.py              # 任务、报告、线程的数据结构
├── state.py               # 全局和单题状态快照
├── context.py             # 作用域隔离和上下文预算
├── supervisor.py          # 单题监督报告与状态归并
├── commander.py           # 全局总指挥决策适配
├── dialogue.py            # 用户对话线程和意图
├── tasks.py               # 任务状态机、幂等和作用域校验
├── verifier.py            # 任务结果验收
├── presence.py            # Agent 和资源工作状态
└── events.py              # 结构化事件和 SSE 适配
```

外部接口尽量保持稳定。

```python
get_global_snapshot(space_id)
get_op_snapshot(space_id, op_slug)
ingest_report(space_id, report)
wake(space_id, reason, focus_op=None)
ask(thread_id, message)
create_task(space_id, command)
ack_task(task_id, agent_id)
report_task_result(task_id, result)
verify_task(task_id)
build_context(space_id, focus_scope, focus_op=None)
```

## 4. 状态分层

### 4.1 全局状态

记录十道题的摘要、优先级、资源占用、当前主攻题、全局风险和最新总指挥决策。

### 4.2 单题状态

每道题独立维护硬约束、当前瓶颈、实验、探针事实、假设、死胡同、headroom、任务、监督报告和风险。

### 4.3 对话状态

保存用户和总指挥的对话线程、当前焦点题目、最近问题、待确认指令和已引用证据。

### 4.4 执行状态

保存任务负责人、任务状态、关联实验或探针、预期信号、中止条件、结果和验收结论。

## 5. 单题隔离

每次总指挥调用都必须显式带 `focus_scope`。

```text
focus_scope=global
```

或：

```text
focus_scope=op
focus_op=03-ctclossv2
```

用户明确指定题目时使用严格单题策略。

```text
scope_policy=STRICT_OP
allow_cross_op_tasks=false
allow_substitution=false
```

服务端在模型输出后进行二次校验。任务的 `op_slug`、证据引用、目标路径和探针目标必须属于当前作用域。跨题任务直接拒绝写入。

全局状态可以向单题上下文提供排名、资源和优先级摘要。其他题目的详细实验、探针和代码信息不能进入当前单题上下文。

## 6. Agent 职责

### 总指挥 Agent

负责全局优先级、方向、跨题资源、重大纠偏、人工升级和用户问答。每次决策默认生成一个主任务，最多生成一个备用方案。

### 单题监督 Agent

负责本题实验队列、重复检查、假设台账、探针汇总、本题短报告、任务拆解和本题验收。监督 Agent 没有跨题调度权。

### 探针分析 Agent

负责噪声判断、隐藏分和本地分对齐、headroom 更新、事实提炼和证据等级判断。

### 探针执行器

负责预约、去重、派发、运行、回流、绑定任务和回报结果。执行器尽量使用确定性代码。

### 确定性治理模块

继续负责租约、CAS、版本、正确性门禁、提测、主号晋升、自动回滚、权限和审计。

## 7. 任务状态机

任务状态如下。

```text
proposed
  -> queued
  -> acknowledged
  -> running
  -> waiting_evidence
  -> verified
```

异常状态如下。

```text
blocked
failed
superseded
expired
cancelled
```

“已执行”和“已验证”分开记录。任务只能由绑定的 `task_id`、`probe_id` 或 `run_id` 验收，不能按照任务类型批量核销。

任务必须保存以下字段。

```text
task_id
space_id
op_slug
bucket_key
parent_task_id
source_report_id
task_kind
title
goal
hypothesis
target_path
mechanism_tags
expected_signal
abort_rule
target_agent
priority
approval_status
status
expires_at
```

## 8. 指令分类

策略指令包括 `REDIRECT`、`BAN_HYPOTHESIS`、`PAUSE_OP`、`RESUME_OP` 和 `FORCE_HANDOFF`。

执行任务包括 `REQUEST_PROBE`、`RUN_EXPERIMENT`、`VERIFY_RESULT` 和 `COLLECT_EVIDENCE`。

资源指令包括 `ALLOCATE_PROBE_QUOTA`、`MOVE_NPU_PRIORITY` 和 `SET_OP_PRIORITY`。

聊天中的自然语言需要先生成结构化任务预览，再根据风险等级自动执行或等待用户确认。

## 9. 用户对话窗口

建议提供独立的 `/manage/commander` 工作台。

### 顶部状态栏

显示总指挥状态、当前焦点、最近决策、待用户确认项和系统告警。

### 左侧战局矩阵

显示十道题的状态、排名、当前任务、监督 Agent、停滞时间、风险和更新时间。

### 中央对话区

支持询问全局、询问单题、请求制定计划和请求下发指令。对话线程与自动督战共享状态。

### 右侧工作状态区

显示监督 Agent、探针 Agent、NPU 节点、提测端和当前任务的实时状态。

### 底部时间线

显示结构化事件。原始日志折叠展示，默认只显示压缩后的高信号摘要。

## 10. 用户可见状态

Agent 状态包括：

```text
idle
observing
summarizing
planning
waiting_probe
waiting_eval
blocked
reporting
offline
stale
```

任务状态包括：

```text
proposed
queued
acknowledged
running
waiting_evidence
verified
failed
blocked
superseded
expired
cancelled
```

每个状态需要显示当前动作、负责人、开始时间、最近心跳、最后报告、阻塞原因和下一步。

## 11. 自动工作流

```text
事件发生
  -> 确定性事件归并
  -> 单题监督 Agent 读取本题状态
  -> 生成本题短报告
  -> 判断是否需要总指挥介入
  -> 总指挥读取全局摘要和本题上下文
  -> 生成方向或任务
  -> 作用域和风险校验
  -> 任务进入执行队列
  -> Agent 接受并执行
  -> 回传结果和证据
  -> 监督 Agent 验收
  -> 总指挥更新全局状态
```

总指挥只在停滞、失配、证据冲突、路线切换、跨题资源调整和人工升级等情况被深度唤醒。普通进度、重复探针和已知门禁由确定性模块或监督 Agent 处理。

## 12. 用户指定题目规则

用户明确指定题目后，当前会话和任务进入严格单题模式。

```text
requested_op_slug=03-ctclossv2
focus_op_slug=03-ctclossv2
scope_policy=STRICT_OP
allow_cross_op_recommendations=false
allow_cross_op_tasks=false
substitution_policy=FORBID
```

总指挥可以报告本题阻塞，可以提出前置条件，可以请求人工决策。总指挥不能自行把任务改派到其他题。跨题调整必须由用户明确发起或确认。

## 13. 迁移顺序

### 阶段一

增加任务状态机、任务事件、严格作用域校验和唯一任务核销。保留现有 Commander 工单作为兼容入口。

### 阶段二

增加单题监督报告和单题上下文编译。监督 Agent 只处理本题，向总指挥提交压缩报告。

### 阶段三

增加全局战局状态和总指挥唤醒策略。把跨题优先级和资源分配纳入总指挥状态。

### 阶段四

增加独立对话线程、指令预览、人工确认和共享状态更新。

### 阶段五

将现有总指挥台改造成全局战局矩阵、对话、任务和 Agent 状态一体化工作台。模型接口和模板设置移到维护页面。

## 14. 验收标准

- 指定题目后任何任务都不会跨题改派。
- 每个任务都有明确负责人和状态。
- 每次状态变化都能在时间线中追溯。
- 用户能看到 Agent 是否工作、等待、阻塞或离线。
- 任务结果必须绑定证据并经过验收。
- 用户对话创建的任务和自动督战创建的任务进入同一队列。
- 总指挥每次读取上下文都能明确知道当前焦点。
- 普通事件不会阻塞平台维护循环。
- 高风险指令必须经过明确审批。
- 现有租约、探针、提测、门禁和回滚能力保持兼容。
