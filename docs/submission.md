# 本机提测与回执核账

工作台和命令行共用 [apex_submit.py](../clients/apex_submit.py) 与 [Hub 提测服务](../app/platform/submission.py)。先完成竞赛 Skill 的本地开发、四集测试与提测审批。CLI 检查提交材料，Hub 核对身份、父版、配额和跨轨相似度。只有本机向 CANNJudge 发送代码和 Cookie。

## 确认批次与测量基线

先从总览核对批次、当前评测阶段和题版。战队切换后默认进入第二批 `b2`，初始公开 10 个点，共 50 个点。第一批 `b1` 归档后仅供查询和复盘。尚未切换的战队仍默认进入第一批。

新请求省略 `--batch` 时，CLI 从 Hub 返回的可信模板中取得战队默认批次，固定到本次操作的后续请求和备份。阶段和题版默认均为 1。为确保预检、确认和本机桥接使用同一范围，建议三条命令都传入总览中的参数，例如 `--batch b2 --round 1 --problem-version 1`。切换批次、阶段或题版后重启桥接。第二批尚未登记可信模板时先联系队长，禁止回退到第一批模板。

按批次与题版分开项目和本机缓存。主号与探针号各自的日配额跨批次共用。平台题号相同或同名题的另一轨 v3 指纹跨批次、跨版本检查。旧平台历史摘要不含完整查重材料，若当批出现旧题，需先核对原始材料和已授权的对照集。阶段增加后先按审批复测或恢复黄金源码，再用带分的 AC 结果显式校准。

## 1. 准备本机环境

从「设置与审计」下载 `apex_submit.py` 和 Cookie 同步插件，或使用仓库内的文件。CLI 仅依赖 Python 3.10 及以上版本的标准库。

1. 按 [插件说明](../tools/cannjudge-cookie-ext/README.md) 在 Chrome 或 Edge 加载解压后的扩展，安装 Native Messaging 接收器或手动启动 `receiver.py`。手动启动的默认端口是 `18765`。登录平台后分别同步主号和探针号。两个槽位使用不同账号。
2. 默认主号会话在 `~/.cannjudge/session.json`，探针号在 `~/.cannjudge/probe_session.json`。采用自定义路径时给 CLI 传入 `--session`。会话文件留在本机，权限为 `0600`。预检通过或被拦截时，Hub 可收到通道和到期时间。
3. 按 [部署方材料策略](material-policy.md) 配置授权。使用本机密钥管理器或私有进程环境注入下表中的配置。不要把令牌写入仓库、命令行参数、测试摘要或审批说明。

| 配置 | 用途 |
| --- | --- |
| `APEX_HUB_URL` | Hub 的 HTTPS 源地址，不带路径。仅限本机开发时可用 HTTP 回环地址 |
| `APEX_HUB_TOKEN` | 本人的内部 Agent 令牌，需要读权限和提案写权限。Web 申请写锁时，令牌所有人必须与浏览器用户一致 |
| `APEX_EDGE_JUDGE_KIND` | 实提时显式选择 `main` 或 `probe`，与进程所用会话、专用凭据和提测材料一致 |
| `APEX_JUDGE_TOKEN` | 独立的专用提测令牌，对应策略中的 `submitter` 身份及本机账号指纹。需要提案写权限，主号另需维护者权限 |

两个通道默认关闭。部署方按空间分别启用，给主号和探针号分配不同的账号指纹、凭据与本地工作目录。Web 页面无需接收专用提测令牌。

## 2. 队长登记可信基线

在私有空间按批次、题目和题版登记，附带当前 X-Apex-Batch 和 X-Apex-Revision。使用维护者内部身份调用 `PUT /api/v1/submissions/reference/{op_slug}`。同一批次的当前题版中，平台题号与算子名一一对应。已有提测记录后，只读内容、文件路径或可编辑权限改变须先换版。下例全部为合成数据，只展示请求结构。

```json
{
  "problem_id": "synthetic-05",
  "template": [
    {"path": "op_kernel/synthetic.cpp", "editable": true, "content": ""},
    {"path": "op_host/synthetic_def.cpp", "editable": false, "content": "\ufeff// readonly\r\n"}
  ],
  "public": {
    "op_kernel/synthetic.cpp": "template<class T> struct X { T* t; inline void y() { if (t != nullptr) *t = T(); }};"
  },
  "probe_shell": {
    "op_kernel/synthetic.cpp": "static unsigned int test(unsigned int x) { return (x << 4) & 255u; }"
  }
}
```

- `problem_id` 使用比赛平台接口接受的实际题目对象 ID。模板包含所有文件和准确的可编辑标志。只读项保留原始 UTF-8 字节，包括 BOM 和换行。可编辑项的内容在登记时清空。
- `public` 填写公开参考，`probe_shell` 填写独立编写的探针壳，两者都覆盖全部可编辑文件。登记前确认其中没有主力源码或黄金快照。
- 将响应中的 `shell_sha256` 单独一行写进**探针工作目录**根部的 `.probe-shell-only`。标记必须是普通文件，禁止符号链接。主线目录不能有此文件。探针须在原文件内按原顺序保留壳的所有有效代码行，包括重复行，最多新增 120 行。查重仍会独立检查全部可编辑代码。
- CLI 根据指定轨道读取 `GET /api/v1/submissions/reference/{op_slug}?track=main` 或 `?track=probe`。另一轨道的历史只提供指纹和连续行摘要。服务端在配额事务内重新取对照集，包括尚未结算的预扣记录。
- 使用 Winnowing 的 7 元词组和 4 个哈希的滑动窗口。两轨都与公开参考逐一比较，主号另与独立探针壳比较，交集占待提交指纹集合的比例达到 35% 即拦截。与另一轨每份历史代码比较时，交集占任一方的比例达到 35% 都会拒单。例如黄金版有 100 枚指纹，探针有 200 枚，重合 40 枚，占黄金版的 40%，因此探针不能提交。这样可避免新探针阻断日后恢复黄金版。同路径连续 25 行有效代码相同也会拒单。

## 3. 主线预检与提测

通过 Web 或 MCP 获取本题写锁。CLI 使用工作目录所在 Git 仓库的 `HEAD` 作为父提交，需要指定其他父版时用 `--git-parent` 传入十六进制提交 ID。代码目录以平台模板根目录为准。测试摘要须为非空 JSON 对象，保存实际测试集、结果与证据引用。

首次主线提测的 `expected_parent_rev` 为 0。后续每次均从 `GET /api/v1/ledger/ops/{op_slug}` 读取最新的 `expected_parent_rev` 和 `golden_sha256`，已有黄金版时追加 `--golden-sha256 "$GOLDEN_SHA256"`。

```bash
python3 apex_submit.py --track main --op "$OP" --kind first \
  --lock-id "$LOCK_ID" --expected-parent-rev 0 \
  --project ./project --tests ./tests.json --dry-run
```

默认执行预检。Cookie 须剩余超过 1 小时，代码须清除调试、XraySpin 和压测跳过宏，只读项须逐字节一致，发往平台的 UTF-8 JSON 须小于 700,000 字节。客户端检查相似度后再交 Hub 校验。预检可向当前私有空间传送材料，不向评测平台提测，不预扣配额。2 秒目标针对本地判断，远端请求和判题另计。

实际提测时移除 `--dry-run` 并提供 `--confirm-submit --note "本轮审批说明"`。分类由操作者明确指定。

| 参数 | 用途 |
| --- | --- |
| `--kind first` | 首提 |
| `--kind retest` | 复测 |
| `--kind retry` | 重试 |
| `--kind restore` | 主号恢复已验收的黄金版，须有源码权限。可省略 `--project` 和 `--tests`，Hub 会逐字节核对材料 |

主线平台出号后推进 `latest`。结果合格时，负责人在总览中手动推进 `golden`，原黄金版转到 `previous_golden`。退化时选择恢复，按恢复计费并保留前两版黄金记录。

## 4. 探针和 Web

探针先在「知识与探针」预约，进入独立壳目录完成本地验证。预检命令如下。

```bash
python3 apex_submit.py --track probe --op "$OP" --kind first \
  --reservation-id "$RESERVATION_ID" --project ./probe-shell --tests ./probe-tests.json
```

探针不传主线写锁、父版本或黄金摘要。正式提测同样需要审批参数。结论在本地计算，再通过 Web 或 MCP 回填。

Web 提测时在本机为指定题目和通道启动桥接进程。

```bash
python3 apex_submit.py --serve --op "$OP" --track main \
  --project ./project --tests ./tests.json
```

桥接只监听 `127.0.0.1:17861`，严格检查浏览器 Origin、Host、请求头、批次、评测阶段、题版、题目和通道。省略 `--batch` 时，桥接在启动时读取可信模板并固定批次。浏览器需允许该 Hub 访问本机网络。页面提交审批信息与写锁或预约 ID，CLI 从启动时指定的目录读取材料。仅执行恢复时可省略代码和测试参数。页面收到平台编号后保持进程运行，等待回执结算。

## 5. 中断核账

确认发送前，CLI 在 `~/.apex-submit/<本机备份编号>.json` 落盘材料，文件权限为 `0600`。Hub 在同一事务预扣配额并保存不可变的源文件、SHA-256、父版、测试摘要和授权记录。平台出号后立即回写，收到终态再完成结算。评测平台与 Hub 之间没有分布式事务。超时、断网或丢失响应时保留预扣，先核账，禁止自动重发。

```bash
python3 apex_submit.py --op "$OP" --track main --resume "$BACKUP_ID"
```

- `--resume` 沿用本机备份中的批次、评测阶段和题版。旧备份缺少 `scope` 时仅按 `b1`、阶段 1、题版 1 核对。显式传入这三个参数时须与原单相符。第一批在途提测须在归档前完成核账。已归档批次拒绝写入，禁止改成新批次重放。
- 已拿到平台编号但未写入本机备份时，人工核实后追加 `--submission-id "$PLATFORM_ID"`。CLI 会先查询平台并核实提交编号、题号和账号。任一标识缺失或不符，保留原预扣与本机备份，停止补录。回放只认同一 Agent 和原始编号，重复回执不重复扣费。
- 平台已判通过但暂时查不到该编号的总分时，Hub 以 `UNSCORED` 完成结算并允许恢复，禁止推进黄金版。分数可查后再次执行 `--resume`，只为原流水补分。补分不改变当时的判题完成时间，也不会覆盖后续提测或恢复记录。
- 确认平台从未收单后，原操作者可在上述命令追加 `--confirm-not-received --note "人工核查记录"`。Hub 记为 `SUBMIT_ERROR` 并解除预扣。已有平台编号的记录不能通过此操作撤销。
- 在「提测与配额」或「设置与审计」按历史平台编号导出证据包。包内有源码、父版、服务端时间、摘要、测试记录、平台回执与访问审计。

## 6. 合成验收

运行 `bash tests/integration.sh`。脚本创建临时 PostgreSQL 17，应用迁移并配置独立 API 角色。[提测演练](../tests/test_submission.py) 使用历史题名 `05-multilabelmarginloss`、自建代码和模拟 Judge。覆盖首提、第二次验收、退化、恢复、回执重放、跨轨拦截、预扣核账，以及本地 2 秒和导出 30 秒的断言。测试不访问实赛平台，也不使用历史源码、真实 Cookie 或真实配额。
