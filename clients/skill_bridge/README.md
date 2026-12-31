# Skill 知识传输客户端

此目录可独立使用，传输与 outbox 只需 Python 标准库。从仓库根目录运行 `python -m clients.skill_bridge`，单独复制目录时从其父目录运行 `python -m skill_bridge`。签名快照另外依赖 `cryptography`，在 Hub 仓库中可通过 `uv sync --locked` 安装锁定版本。

## 持久化与发送

- `distill batch.json` 写入本地 SQLite。可用 `distill -` 读取标准输入。JSON 采用协议 v2，包含 `workspace_id`、`round_id`、`four_questions`、`proposals` 和 `evidence_refs`。四问各带 `status` 和 `reason`。缺省的批次键由工作区和轮次派生，发出后一直沿用。
- `flush-outbox` 在连接恢复后发送。收到 Hub 的 `server_received` 回执后才标记 `acked`。临时错误保留待发项并安排退避，确定性拒绝保留为 `dead`。
- `outbox-receipt <key>` 查看本地申请记录，`proposal-status <uuid>` 查询服务端治理状态，`hub-status` 查看服务状态和本地队列计数。收件回执可供下轮查状态，知识是否生效取决于发布版本。

每个团队使用独立的 `APEX_HUB_PROFILE`。数据保存在 `APEX_HOME/profiles/<profile>/`，默认根目录为 `~/.ascend-apex`，应放在本机磁盘。配置 `APEX_HUB_URL` 为 Hub 的 HTTPS origin，本地开发可用回环 HTTP。`APEX_HUB_TOKEN` 从环境读取。首次连接会把 profile 绑定到认证后的空间和团队，后续连接会核对该身份。

## 验证快照与固定轮次

将可信的服务端 Ed25519 公钥文件路径和匹配的 key ID 分别设为 `APEX_RELEASE_PUBLIC_KEY` 和 `APEX_RELEASE_KEY_ID`。`sync` 核对签名、空间、发布序号、撤销 epoch 和所有文件哈希，然后更新本地缓存指针。下载中断时保留以前的已验证版本。

`pin-round <workspace_uuid> <round_id>` 为该轮首次选择版本，之后重复运行返回相同版本。`--offline` 用于断网时显式读取缓存，结果标记为 `stale`。尚无可用快照时返回 `seed`，供原有 Skill 流程选择包内基座。观察到撤销 epoch 推进后，已固定的旧快照返回 `needs_review`，新轮次在同步到匹配版本前使用 `seed`。

离线和在线的 `pin-round` 均默认使用第二批初版（`--batch b2 --problem-version 1`）。请对照总览指定题版，例如 `pin-round <workspace_uuid> <round_id> --batch b2 --problem-version 2 --offline`。第二批只接受签名清单中 `offline_scope` 为 `general` 的快照，离线文件限通用知识与保护规则。复盘第一批初版时显式传 `--batch b1 --problem-version 1`，才可读取升级前固定的轮次及旧版签名快照。

需要通用快照却遇到旧清单时返回 `needs_review` 和原因 `GENERAL_SNAPSHOT_REQUIRED`，退出码为 1。客户端保留原缓存与原轮次记录，不返回快照路径。待服务端发布通用快照后运行 `sync` 再固定新轮次。客户端按批次、题版、`workspace_id` 和 `round_id` 分别固定快照。四问队列仍按工作区与轮次生成幂等键，请为每个批次和题版使用独立的工作区 UUID 与 profile。

## 基线核验

`legacy-preview <archive.zip>` 按原始 v1.1.0 校验值核对 ZIP，并输出 Layer 0 文件计数、旧条目等级、算子族、案例和 INDEX 引用核验结果。可用 `--include-file-hashes` 生成逐文件校验清单。命令只读扫描归档，迁移与原 Skill 接入可基于它的输出继续开展。

## 本地轮次结算

`settle-round <op-dir> <baseline.zip> <result.json>` 处理已保存的最终提测结果。JSON 提供 `workspace_id`、`problem_id`、十进制 `submission_id`、`final_status`、`total_score`、`vis_times` 和 `best_times`。可另传 `rank`、`total_cases`、`prev_vis_sum`、`prev_hid45`、`local_geomean` 和单行 `note`。上轮分数与连续未提升计数取自现有 `KNOWLEDGE-BASE.md`。命令用经校验的原脚本计算分数、分档和熔断，保留原判定报告及熔断退出码 3。

回写前会在工作区的 `.apex-round` 保存完整计划。下次结算会先完成中断的写入，也可单独运行 `recover-round <op-dir>`。同一工作区、题目和提交 ID 的重放返回原回执，结果变化会报冲突，低于已记录 ID 的迟到结果不会参与结算。两份文件的读者应在继续 Skill 工作流前运行恢复命令。接入后应统一经此命令写回轮次结果，避免绕开工作区锁并发写文件。
