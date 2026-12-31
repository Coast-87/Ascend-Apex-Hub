---
name: ascend-apex-thin
description: Ascend Apex Hub v3.1 远程 MCP 协作。查询单题事实、领写锁、交接、同步已授权回执和提交知识候选。
version: "3.1.0"
---

# 战队协作

本地使用 `ascendc-op-contest-kit` 开发与校准，信息问题先读 `apex://skill/probe.md` 或本地 `ascend-apex-probe`。严守单变量 A/B、精度、ELF、mssanitizer、msprof 与主号 latest 防护。Hub 的锁、配额、公告和预约都不能替代用户的提测批准。

## 开工和交接

先用 `wf_get_op_overview()` 核对战队默认批次和 `batch.read_only`。切换后默认进入第二批 `b2`，初始公开 10 个点，共 50 个点。第一批 `b1` 归档后仅供查询和复盘。查历史时显式传 `batch_id="b1"`，禁止在只读批次领锁、预约、提测或写回。

下文所有远程工具显式传 `batch_id`，写入同时传该批次的 `revision`，过期时重新核对。以 `batch.evaluation_round_id` 和 `batch.problem_versions[op_slug]`（省略时为 1）确认阶段与题版。本机 CLI 对应 `--batch`、`--round`、`--problem-version`。每批每题版分开目录与缓存。离线 `pin-round` 默认第二批初版，第二批只用签名通用快照。通用知识按原条件与证据等级复用，跨批次查询的题目经验仅供参考。不同阶段不能直接比成绩。出现 `needs_recalibration` 时，按原审批流程复测或恢复黄金源码，取得本阶段带分 AC 后再显式校准。

1. 用 `wf_get_op_overview(op_slug)` 核对 latest、golden、previous_golden、在途单和备注。用 `wf_query_kb(op_slug, q)` 及 `wf_query_probes(op_slug)` 查证。只读分析、PMU、探针不领主线锁。
2. 写主线才用 `wf_claim_task(op_slug, expected_parent_rev, golden_sha256)`。原样传入总览中的父版与摘要，首次为 0 和 null。每次长测前调用 `wf_heartbeat(op_slug, lock_id)`。锁过期或版本有变化就暂停，重新核对基线。
3. 本地按四组 PMU 核查流水利用率、内存、UB 和标量停顿，检查对齐、同步和双缓冲。每次只验证一个假设。标尺失配时先复核冷暖、shape 和 L2，对照 vis_times、est_hid，校准到相关性至少 0.75。
4. 经批准后由本机 apex_submit.py 统一提测。默认 dry-run，实提另需 --confirm-submit --note。禁止将主线候选或黄金版发给探针号。平台编号和结果由 CLI 自动记账，掉线先用 --resume 核对。仅在原调用身份补录已获授权的回执时使用 `wf_sync_submission(action="report", body=...)`。验收无退化后，用 `action="promote"` 和当前 op_slug、lock_id、expected_parent_rev、golden_sha256 显式推进黄金版。失败或退化时核对恢复预留并按审批通过 CLI 恢复黄金版。
5. 结束时用 `wf_release_task(op_slug, lock_id, handoff)` 交接当前版本、下一步和风险，不超过 10 行。

## 记录证据

- 先查历史。确有缺口时，`wf_reserve_probe(op_slug, hypothesis)` 预约独立壳，重复时查询已有记录。通过 check 参数预检不会直接提测。用 `wf_submit_fact(kind="probe", body=...)` 回填 reservation_id、delta_est_hid、delta_wall、vis_times、buckets 和 conclusion。公开点模式改填 reservation_id、points 和 conclusion。每项包含已公开的 point_id、time_i、best_time_i，已知时可补 shape 和 dtype。只记录实测点，vis_sum 只对这次回填的点求和。
- 四问蒸馏后用 `wf_submit_fact(kind="knowledge", body=...)` 提交 category、title、conditions、counterexample、evidence、content，按题补 op_slug，默认仅本批次本题版生效。通用知识不填 op_slug。category 取 operator、hardware 或 pitfall。回执为候选，队长审批后才发布。
- 摘要保留实测与反例，避免原始日志。勿将 Cookie、令牌、主力源码或可还原补丁写入知识、探针、备注与交接卡。
