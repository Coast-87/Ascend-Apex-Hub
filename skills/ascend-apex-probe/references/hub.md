# 本地推演与 Hub 交接

在本地使用本包的 probe_math、check_score 和 attribute_review 脚本。独立保存原始测量、历史报告和交接包，无需向 Hub 导入研究项目。没有 Hub 时只读已授权的本地资料，证据不足就写明缺口。

先查 `wf_get_op_overview()`。以下工具均传 batch_id，写入另传该批次 revision。默认查询当前题版和评测阶段。历史探针可显式指定 problem_version_id 和 evaluation_round_id。跨批、跨版或跨阶段结果仅作参考。

1. 使用 `wf_query_probes(op_slug)` 核对题目、假设、测量和桶图。已有充分证据就停止。主线写锁不影响探针查询或预约。
2. 需要新观测且获准时用 `wf_reserve_probe(op_slug, hypothesis)`。同批、同题版、同评测阶段、同假设已有结论或 24 小时内已预约时禁止重复预约。预约不授予提测权限。
3. 仅获准的本机执行端可凭预约 ID 走独立壳通道，遵守[双轨门禁](gate_policy.md)。保留观测 ID、对照条件、可比性和未决项。任何断线先对账。
4. 本机推演后用 `wf_submit_fact(kind="probe", body=...)`，或「知识与探针」回填。隐藏分布模式的 body 包含 reservation_id、delta_est_hid、delta_wall、vis_times 数组、buckets 数值映射及 conclusion。公开点模式改填 reservation_id、points 和 conclusion。每项包含已公开的 point_id、time_i、best_time_i，已知时可补 shape 和 dtype。只记录实测点，vis_sum 只对这次回填的点求和。本人或队长可回填一次，未测项不能用零冒充。
5. 结论不代表正式候选验收。共享知识要另提候选，禁止在共享文字中写入凭据、源码或可逆差分。
