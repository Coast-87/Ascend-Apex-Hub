# 研究记录和计分

Hub 将原探针台账与研究结论分开保存。只核对现有回执时，使用[探针证据复核](probe-review.md)。需要保存证据依赖、计算过程和预测时，使用下列接口。全部示例均为合成数据。

## 部署与兼容

按原部署流程先执行 `alembic upgrade head`。迁移 `0036_research_entries` 只新增一张表和索引。API 角色受空间 RLS 约束，只能 SELECT 和 INSERT。旧接口参数、提测、判分、节点分类、知识发布与 Skill 资源均保持原行为。无额外服务或依赖。回退应用时可保留表，降级迁移会删除研究历史，须先备份。

如需绑定本实例的原生探针回执，维护者需配置 `APEX_RESEARCH_PLATFORM` 与 `APEX_RESEARCH_COMPETITION_ID`，并核对已有 OpConfig.problem_id。空值禁用原生绑定，其他查询和独立归档仍可用。不要在同一 op_slug 下混用多个赛事的原始回执。迁移不会将历史数据自动发布或导出。

## 最小示例

对 `POST /api/v1/probes/research/entries` 发送以下 JSON。写入需同时具备 `proposals:write` 和 `knowledge:read`。先用 `dry_run: true` 核对返回的 new、duplicates、audit 和 results，再用相同内容和 `dry_run: false` 落库。

```json
{
  "scope":{"platform":"example","competition_id":"demo","problem_id":"1","op_slug":"demo"},
  "dry_run":true,
  "entries":[
    {"id":"r1","kind":"rule","available_at":"2025-01-01T00:00:00Z",
     "data":{"status":"historical","source":"synthetic","formula":"log","base":1.5,"cap":100,"factor":1,"bonus":0,"total_cases":2,"public_ids":["one"],"equal_weight":true,"decimals":2}},
    {"id":"s1","kind":"snapshot","available_at":"2025-01-02T00:00:00Z","execution":"success","validity":"valid","depends_on":["r1"],
     "data":{"rule_id":"r1","observed_at":"2025-01-02T00:00:00Z","submission_id":"demo-1","submission_type":"ordinary","version_hash":"version-a","testset_id":"panel","tbest_snapshot_id":"tb1","actual_score":60,"points":[{"id":"one","latency_us":3,"tbest_us":2}]}},
    {"id":"calc1","kind":"calculation","available_at":"2025-01-02T00:00:00Z","operation":"score_snapshot","inputs":{"rule":"r1","snapshot":"s1"}}
  ]
}
```

`results.calc1` 应给出公开贡献 25、隐藏余差 35、隐藏均分 70。保留原分和计算分，余差不分配到未知组。归档快照中的测量有效性由提交方声明，不自动赋予平台认证。若改用 `data.probe_record_id`，服务端会复核原生回执并读取分数、时刻、耗时和参考时间，拒绝指定版本。无快照时保留版本未知，诊断回执不能充当普通版本的实分训练目标。

查询使用 `POST /api/v1/probes/research/query`，权限为 `knowledge:read`。MCP 将同一请求体放在 `wf_query_probes` 的可选 `research` 参数中，不同时传 review。MCP 只读，不续租。省略这两个参数则维持原行为。两个接口返回同一计算 ID 和结果。

```json
{"scope":{"platform":"example","competition_id":"demo","problem_id":"1","op_slug":"demo"},"view":"evidence_trace","entry_id":"calc1","level":2}
```

## 证据与纠错

每条记录由认证空间、平台、赛事、题目、op_slug 和条目 ID 共同识别。批内按依赖顺序提交，最多 500 条、规范化 JSON 不超过 2 MB。同一范围串行写入。相同 ID 和内容重放不增记录，异内容复用返回 409。整批校验后才写入。缺少依赖、时间倒置或跨范围引用会拒绝整批。协议字段、生产者和 Skill 版本随记录保存。扩展字段放在 data，保留原文。所有日期都要带时区。

- `question / batch / request` 分开存问题、批次及每次请求。失败请求照录，不当作回执。用 question_id、batch_id 过滤或标记来源。
- `evidence / observation` 记录原件指纹、source_ref、reproduce_ref、原始值、单位、方向和限制。source_files 使用相对路径到原始 SHA256 的映射，服务端按有序 JSON 求源码摘要。包、Host、Kernel、runner 的摘要分开。只提交允许留在空间内的内容。受限原件使用 restricted=true 的 evidence，仅允许 approved_ref 和可选 artifact_hash，查询只给不透明代号。
- `claim` 一项属性一条结论。subject 和 attribute 定位主张，context 给出它依赖的条件。data.subject_kind 可设 case 或 group，data.form 可记录 exact、range、candidates、excluded、conditional。execution、validity、verdict、acceptance、grade 各自独立。value_state 区分 VALUE、UNKNOWN、UNTESTED、FALSE、NA 和 CONFLICT。零是 VALUE。supports、refutes 和 depends_on 分列支持、反证和前提。确认需要有效来源，原件摘要仅提供追溯线索。
- `relation` 保存交并、互斥、前提、联合解、误差等。data.solutions 为完整可行解数组时，服务端只提取每个解都具备且值相同的字段。候选数量不代表概率。仅边际统计不构造联合解。
- `experiment / decision / acceptance` 保存实验、备选决策和复核意见。验收用 depends_on 指向对象。更正时新记录指定 supersedes 和 reason。撤回用 revision，data.action 取 withdraw 或 review。验收、修订及 verified 规则限维护者。依赖项按图转为待核，原始结果继续可见，独立证据保留。
- 查询可用 question_id、subject、version_hash、as_of 和 recorded_before 限制范围。as_of 限当时可用证据，recorded_before 限服务端实际入库时间。context 按声明的依赖匹配，未声明的条件不会自动推断。offset/limit 对结果分页，summary 为本次过滤范围的统计。level 1 为摘要，2 展开关联和条件，3 保留允许展示的原始记录及指纹。
- view 支持 operator_overview、case_profile、group_profile、knowledge_gaps、evidence_trace、experiment_history、counterexamples、compare_versions、prediction_review 和 handoff。handoff 的 role 可为 probe、optimization 或 planning，仅做展示筛选，不授予权限。

## 交接导入

`POST /api/v1/probes/research/handoff` 接收 scope、available_at、summary、tables 和 dry_run。默认预演。summary 传原协议 JSON，tables 将 costs、observations、conclusions、relations 四张表转成行对象数组，不传文件路径。批内别名按批次和类型生成稳定 ID。原 conclusion_id 保留，claim_id 指向新主张。缺关键身份或缺依赖时隔离待核，禁止把受限原文塞进交接包。旧等级和验收标签留在原文，不自动发布或升级。

## 计算、预测与反馈

在 entries 中以 inputs 指向同一范围内的已冻结条目。普通计算使用 calculation，预测和反馈分别使用 prediction 和 feedback。未通过前提的读数保留 missing 原因；修正后使用新的计算 ID。不得用单次历史结果直接修改模型或样本。

| operation | 输入和限制 |
|---|---|
| score_point | rule 及 data.latency_us、tbest_us。时间为正的有限数。 |
| score_snapshot、public_hidden_split | rule、snapshot。使用同期规则和逐点 TBest，校验生效期、总数、点名、权重、封顶、舍入及奖励。非等权须提供全量 weights。 |
| group_contribution | groups 指向有效 evidence。各组提供 members、hit、basis、weight、mean_delta。拒绝重叠，不完整时只报已识别部分。 |
| score_sensitivity | rule 及 score、share、reductions、可选 target。给出等分假设下的上限和所需降幅。 |
| compare_versions | baseline 和 candidate。平台对照另带 baseline_rule 和 candidate_rule，分列各自参照与统一参照的公开分差。本地对照核对设备、批次、方向、面板、窗口、统计及版本绑定，单独报告回退点和漂移。 |
| forecast | baseline、rule；M1–M3 还需 before、after 两个实验。M1 迁移相对变化，M2 迁移绝对差，两者在 mapping 中声明逐点参照及权重。M3 还需绑定 groups 与分组依据。M0 沿用基线。可选 fit 只能引用已保存的校准。 |
| feedback | prediction、baseline 和 candidate。版本、测试集和参考值可比后追加误差、方向、还原率和区间命中。实际增分为零时还原率未定义。 |
| calibrate | 以任意不同别名引用已验证反馈，data 给出目标分层、截止时间和候选摘要。拟合仅使用更早可用的独立版本对，排除目标。 |
| backtest | 引用同层反馈，按时间滚动回测并对照 M0。另传 policy 时，按预先验收的 decision.data.criteria 评价已冻结的事前预测。 |
| explain_error | feedback 及 data.bounds 中有依据的 E01–E09 误差上界。E10 为尚未解释的下界，不分摊因果。 |

预测类型 prospective、replay、scenario 分开。事前预测使用服务器入库时间冻结。实验时间窗用从 1 开始的闭区间，例如 [1,40] 和 [41,80]，不得合并不同窗口或同一版本对重复计数。不同模型、架构、得分区间、面板、时期、权重和规则分别回测。无依据仅保留测量；条件情景标为 E1，有可回放证据标为 E2。事前证据达到预先声明的排序门槛并优于 M0 才可到 E3，绝对分、增量和区间覆盖也通过才可到 E4。等级仅作复核，不更改发布和选版。区间覆盖率是实测比例，不是置信水平。

完整 JSON 构造、分层字段、反例和冻结链见 [合成回归](../tests/test_research.py)。按原仓库方式运行 `bash tests/integration.sh` 和 `bash tests/smoke.sh`。

### 如何复核事前预测

1. 先冻结 rule、基线 snapshot 和同批 experiment。实验声明 architecture、device、toolchain、runner_hash、host_hash、kernel_hash、version_hash、panel_hash、weights_ref、batch_id、anchor_id、direction、window、launch_count、statistic 和按 case ID 索引的 times。实验版本可不同，配对条件必须相同。
2. 维护者在数据截止前写入已验收的 decision。其 data.segment 固定 architecture、era、model、model_version、window、panel_hash、score_band、weights_ref 和 rule_id。data.predictions 为预测 ID 到 [基线摘要, 候选摘要] 的映射。data.criteria 显式指定 minimum_pairs、min_direction_accuracy、max_score_mae、max_delta_mae 和 min_interval_coverage。
3. 在目标回执出现前写入 prediction。可分别冻结不同窗口的预测。反馈时引用原预测、原基线和候选快照；输入版本不符、参考时间变动、计分不自洽或目标提前出现时，不能将该反馈纳入验收。
4. 通过 backtest 的 policy 和反馈引用核对整份清单。预登记缺漏、重复版本对、事后选取子集、混入回放或分层不符都不能取得前瞻等级。展示校准前后的增分，误差用当时冻结的最终预测计算。不给未识别的隐藏组生成虚构真值。

评分与证据使用以下边界。服务端检查声明和记录间的一致性，无法证明用户提供的外部档案真实完整。估分口径变化时追加新规则和新预测。查询按一个题目范围加载历史以追溯依赖；大规模归档前请先用实际数据量验证内存与时延。
