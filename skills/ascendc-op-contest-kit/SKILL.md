---
name: ascendc-op-contest-kit
description: 昇腾 Ascend C（CANN 9.1.0 / 910B）算子竞赛战队协同主战技能（v2.6.0）。融合「双轨探针隔离（probe_shell_rev 与 main 直通）+总指挥自动核销+探针去重共享+主号回滚保护」与「立尺子+0探针定盘 → 冷/热双口径X光+Headroom排序 → 业务破顶 → 70→85+ Stage 3.5 微架构七招 → 编译/ELF/单变量硬门禁 → h/v 去噪与熔断闭环」。
version: "2.6.0"
---

# Ascend C 算子竞赛实战工具箱（v2.6.0 · 战队协同双轨隔离版）

> **硬约束**：单卡 910B 串行执行；所有结论必须由本地标尺、`msprof` 或平台日志证实；**探针号与主号严格双轨隔离**——严禁将主力代码、候选或黄金快照发往探针号（`target_kind="probe"`）；轻量探针仅允许基于 `commander_block.probe_isolation.probe_shell_rev` 提测；主力候选过本地四门禁并满足相关性校准阈值后**直通主号**，严禁绕开 Hub 私自本地直提主账号或跨号泄露核心源码。

## Stage 0：Hub 战队协同、总指挥指令与下游先总结再上报

接入 Ascend Apex 工作台 MCP 后，每轮开工与收工必须遵守：
0. **主战技能首次自动安装与后续自动更新**：开工前检查 `~/.gemini/config/skills/ascendc-op-contest-kit/.apex_skill_meta.json`，并在 `wf_claim_task` 传入本地 `client_contest_kit_version` / `client_contest_kit_sha256`（未装传 `"none"`）。若返回 `INSTALL_REQUIRED` / `UPGRADE_REQUIRED`，或与 `commander_block.contest_kit.sha256` 不一致，立即执行 `python3 ~/.apex-edge/apex_edge.py sync-skill --bundle contest-kit --if-needed`（未装自动安装，已装一致静默跳过，云端发版自动热更新）并重新加载本技能。
1. **开工领桶与查共享**：先调 `wf_get_op_overview` → `wf_claim_task` 领取独占桶租约，并调用 `wf_query_kb` 与 `wf_query_probes(op_slug)` 读取全队知识与已探明探针事实，严禁重踩 `tried_strategies` 与 `commander_block.dead_ends`。
2. **遵循 `commander_block` 与 `skill_overlay`，并实时同步本地前沿**：每次 `wf_claim_task` / `wf_heartbeat` / `wf_sync_frontier` / `wf_submit_candidate` 返回的 `commander_block` 均为实时约束：
   - 硬禁令（`BAN_HYPOTHESIS` / `HARD_BAN`）与队长人工指令必须严格执行；若本地前沿已领先且 AI `REDIRECT` 带 `advisory: true`，视为参谋建议，结合本地实测择优采纳而不盲目回退已赢方向；
   - 当 `commander_block.force_handoff == true` 时，**立即停止新改动**，整理 `<=10` 行精简交接单通过 `wf_release_task` 交棒并开启新会话，防止长上下文幻觉；
   - **本地前沿跟跑同步（Local-First）**：常规心跳调用 `wf_heartbeat(task_id, progress_note, frontier={opt_tag, active_direction, local_metrics, momentum, recent_wins, recent_dead_ends, need_help})`；每当本地验证出新局部最优（如 `opt50b`）或大改核函数时，调一次 `wf_sync_frontier(op_slug, opt_tag, file_overrides={...}, ...)` 写入非金基线工作快照 `working_rev`，自动核销滞后指令并让 Hub 总指挥看到你的真实最新代码。
3. **下游先总结再上报（严禁灌原始日志，必须走 MCP 闭环）**：
   - 单变量改动通过门禁后必须调用 `wf_submit_candidate(...)` 交给 Hub 算力池与自动提测队列（不要仅在服务器本地跑完不入库）；若已完成某条总指挥指令，顺手传入 `fulfilled_directive_ids` 自动核销。
   - 调用任何 MCP 上报字段前，先在本地把编译 stderr、sanitizer 堆栈、`msprof` 表格提炼为 `<=120 tokens` 的高密度短报告：
   - `wf_submit_candidate(hypothesis)`：`[PMU 瓶颈证据] + [单变量改动] + [预期收益]`
   - `wf_heartbeat(progress_note)` / `wf_release_task(reason)`：`[已证结论] | [阻塞根因] | [下一步]`
   - `wf_record_probe_result(conclusion/facts)`：`[去噪指标与节点口径] + [可复用客观事实]`

---

## 双轨节奏

| 轨道 | 触发时机 | 目标 | 允许做的事 |
| :--- | :--- | :--- | :--- |
| **热调轨（Inner Loop）** | 每次改代码 | ~15s/轮 | `-DFOCUS_MODE` 快编 + 目标 `--shape-idx` 测速（微核必看 `Run#0 Cold` + `aiv_scalar_time`）。不跑全量回归、不写长报告。 |
| **门禁轨（Milestone Gate）** | `keep` / 提测前 | 零翻车 | 关掉所有调试宏 → `guard_check.py --slim-audit --diff-base ...` → 全量精度 + `mssanitizer` → RMIT A/B 与多档 L2 回归 → `score_and_ledger.py record --from-result ...` → 提炼短战报通过 MCP 上报。 |

---

## Stage 1：立尺子 + 0 探针定盘

1. **红线与泛化对齐**：开题先读 `ref-tbe/` 与 `op_def`（全 dtype/format、输入输出必加 `.AutoContiguous()` 防 `ACL 561000`、空张量、非 32B 对齐、NaN/Inf）。
2. **搭建无毒标尺**（基于 `assets/bench_aclnn_template.cpp`）：
   - **单进程单 `--shape-idx`**（规避 CANN 9.1.0 `libnnopbase` 动态输入个数递增 SIGSEGV）；
   - **循环内每次独立调 `GetWorkspaceSize`**（executor 单次消耗）；
   - **防假内置 TBE**：测 `--builtin` 必须 `unset ASCEND_CUSTOM_OPP_PATH`（模板已内置致命拦截）；
   - **三档 L2 + 冷启动**：支持 `--l2-mode {hot, mid32m, cold256m}`（注意 CANNJudge 中等 shape 偏 L2 命中态，切忌只看 `256 MB` 极冷冲刷调大核数），并始终输出 **`Run#0 Cold`**（`< 10 µs` 微核以 `msprof` Cold#0 + Warm 双口径为准）。
3. **建代理集与账本**：覆盖 5 类桶（微核 `<=16KB`、窄非对齐行、中等 `16–512KB`、大张量 `HBM-Bound`、特殊/单输入边界），立刻跑首次体检与 0 探针榜单法医：
   ```bash
   python3 scripts/guard_check.py --code-dir ./code --bench ./bench.cpp --slim-audit
   python3 scripts/score_and_ledger.py init --ledger ./ledger.json --op <OpName> --baseline-platform <Score> --baseline-vis-mean <Vis>
   python3 scripts/score_and_ledger.py forensics --input ./leaderboard.json --my-vis <Vis> --my-total <Score>
   ```

---

## Stage 2：冷/热双口径 X 光 + Headroom 排序

1. 同步采集 Custom 与**真原生 Built-in**（`unset ASCEND_CUSTOM_OPP_PATH`）的 `msprof --aic-metrics=PipeUtilization --task-time=on`。
2. 运行 X 光分析与悬崖排序（自动解析 `Block Num`、并排输出 `Run#0 Cold` 与 `Warm` 绝对耗时，以及 `COLD_SCALAR_GAP` 警报）：
   ```bash
   python3 scripts/msprof_xray.py --custom ./prof_custom --builtin ./prof_builtin --drop-warmup 3
   python3 scripts/msprof_xray.py --grid ./custom_vs_tbe.csv --weights ./ledger.json --top-k 12
   ```
3. **按 Headroom 而非裸权重排序**：
   $$\text{Headroom}_b = \text{Weight}_b \times \left(1 - \frac{\text{Score}_b}{100}\right)$$
   - 跳过已饱和（`TBE/Custom >= 1.0`）的点；
   - **优先攻打 `Headroom` 最大、而不是“当前得分贡献最大但已接近 90 分”的桶**。

---

## Stage 3：业务与算法破顶（50 → 70+ 分）

先按 `references/optimization_matrix.md` 第一、二阶段一次性堵崖与破顶：
- **Memory-Bound（`MTE2/MTE3 >= 55%`）**：512B L2 对齐切核、全 32B 对齐 `DataCopy` 快路径、2D `DataCopyPad`/UB `Gather` 行拼装、`EVENT_ID0/1` Ping-Pong 双缓冲。
- **Vector-Bound（`Vec >= 55%`）**：数学降维（避开长延迟 `Exp`/`Ln`/`Div`；若有投机缩放路径须测高动态范围/尖锐分布防回退翻车）、拉长向量步长。
- **Scalar-Bound（`Scalar >= 30%`）**：`Brcb`/`Gather` 替标量循环、把建表藏进 `MTE2` 延迟窗。
- 收益 `3%–10%` 的临界改动必须用 **RMIT 交替 A/B**（同步切 `ASCEND_CUSTOM_OPP_PATH` 与 `LD_LIBRARY_PATH`）确认，严禁相隔几分钟先后测。

---

## Stage 3.5：框架与微架构破顶（70 → 85+ 分，熔断强制入口）

> **触发条件**：总分进入 `70+` 停滞、触发 **2 轮无增益熔断（exit 2）**、收到总指挥 `REDIRECT`/`escalate_arch` 指令、或 `msprof_xray.py` 报出 `[COLD_SCALAR_GAP]` / 微核热态已逼近底噪。**立即停止调路由阈值与核数微调**，按以下 7 招逐项排查（代码模板见 `references/ascendc_910b_patterns.md`）：

1. **空核剥洋葱（5 分钟定天花板）**：把热核改纯 `return;`，对比「我方空核 vs 原生内置完整核」的 **Cold#0 + Warm** `dur / aiv_scalar_time / cycles`，立刻分清差距在框架桩还是业务逻辑。
2. **单 `.o` 合并（`DataTypeForBinQuery` / `DtypeByte`）**：字节无关或同位宽算子把多份 dtype `.o` 合并为 1 份，编译压至 ~37s、彻底解除平台 ~280s TLE 红线并释放模板预算。
3. **Zero-TPipe + 裸抽象层**：去掉 `TPipe`/`TQueBind`/`GlobalTensor`/`ListTensorDesc` 包装，改裸 UB + 静态 `EVENT_ID0/1` + 零拷贝 GM tiling 指针（无 `TPipe` 的向量核务必调用 `InitSocState()` 防脏核 `ACL 507035`）。
4. **2–3 load `PACK64` 位打包**：910B4 多核并发读同一 `__gm__` 每次 64b load 耗 `0.22–0.48 µs`；把大核热参数打包进 `tilingData` 前 32B 的 2–3 个 `uint64_t`，核内位移解包，消除 GM 栈溢出。
5. **512B L2 对齐 + 910B4 半核分段曲线**：大核切核与 UB 槽位对齐 512B；按 910B4 物理拓扑（20 AIC × 2 AIV）控并发（`<=16KB` 1 核、中形控核防 L2 争用、`<=8MB` 封顶半核 20、`>8MB` 满核）。
6. **硬件指令级降维 + 反汇编盯体积**：查 `dav_c220` 头文件（32B `copy_gm_to_ubuf` 替代高微码开销 `align_b8`、`leftPad/rightPad + 向量 Or` 零跨步拼写、`vnchwconv`）；用 `readelf -sW` / `llvm-objdump` 严控微核 `.text` 不膨胀。
7. **4 组深度硬件 PMU 联查**：`PipeUtilization` 看不出差距时，补采 `Memory` + `L2Cache` + `MemoryUB` + `ResourceConflictRatio`，抓额外 L2 写、UB 有效带宽腰斩与栈溢出。

---

## Stage 4：硬门禁回归（`keep` / 提交前必跑）

1. **清除所有热调宏**（`FOCUS_MODE` / `SKIP_*` / `XRayDelay`），执行全套静态 + 编译预算 + ELF 膨胀 + 单变量检查：
   ```bash
   python3 scripts/guard_check.py --code-dir ./code --diff-base ./golden_prev/code \
     --elf-base ./opp_prev --elf-cur ./opp_cur --slim-audit --git-stat
   ```
   - `COMPILE_BUDGET_TLE`（`有效 dtype × schMode > 155`）直接退 1 拦停（`>135` 告警提示单 `.o`）；跨层/多热核混改退 2 拦停；热核 `.text` 净增 `> +256 B` 触发 `HOT_ELF_BLOAT` 告警。
2. **全量泛化精度 + `mssanitizer --tool=memcheck`**（含多核非对齐写 `-t racecheck`），0 error 方可提测。
3. **滚动 `--prev` 非线性代理打分**（`DOMINANT_CLIFF` 一票否决主桶退化 `> 1.5%`）。

---

## Stage 5：节点去噪记账、全队探针防重共享与相关性闭环

1. **每次线上/探针评测后必须立刻本地入账并上报短结论**：
   ```bash
   python3 scripts/score_and_ledger.py record --ledger ./ledger.json --tag <Tag> \
     --hypothesis "<Single variable>" --decision keep --from-result ./result.json --local-proxy <Proxy>
   python3 scripts/score_and_ledger.py corr --ledger ./ledger.json --normalized
   ```
   - 自动计算 **`h/v = est_hid / vis_mean`** 与折算到基线节点的 **`norm_score`**，彻底过滤 CANNJudge 快/慢节点 `±3–4` 分漂移。
   - **2 轮强熔断**：连续 2 轮 `h/v` 净增 `< +0.005`（退出码 2），立即停止微调、转入 **Stage 3.5** 并等待或申请总指挥破壁诊断。
2. **全队探针协同（双轨隔离，仅基于 `probe_shell_rev`，强防重共享）**：
   - 打探针前先读 `commander_block.probe_isolation.probe_shell_rev` 并调 `wf_query_probes(op_slug)` 与 `wf_reserve_probe(op_slug, target_signature, probe_kind, hypothesis)`；
   - **严禁把主力 `base_rev` / `parent_rev`、候选代码或黄金快照传给 `wf_submit_probe_only`**；仅允许白名单探针类型（`shape_bisect`、`hidden_score`、`node_noise`、`cold_scalar`）且有效新增行数不超限，Hub 派发终闸与 Edge 会拦截任何血统越界或源码高雷同（`Containment >= 0.35` 或连续同构 `>= 25` 行）的提交；
   - 若返回 `DUPLICATE_REUSED`（`reused: true`）直接复用历史结论；若返回 `IN_FLIGHT_WAIT` 等待队友结果；仅返回 `PROCEED` 时执行新探针，严禁同一 `(op_slug, target_signature)` 重复打探针；
   - 探针跑完立刻调 `wf_record_probe_result(...)` 沉淀永久共享事实（本地记账加 `--is-probe`）。
3. **短上下文接力**：随时运行 `python3 scripts/score_and_ledger.py status --ledger ./ledger.json` 恢复最优 `h/v` 与熔断状态，配合 `wf_release_task` 精简交接单无缝换班。
