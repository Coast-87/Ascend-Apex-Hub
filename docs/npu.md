# 910B 在线与占用状态

在本机能执行 `npu-smi info` 的 910B 主机上运行 [apex_npu_status.py](../clients/apex_npu_status.py)。脚本仅依赖 Python 3.10 以上版本的标准库。它向 Hub 上报一张指定物理卡的状态，不接收、编译或运行远程任务。

## 上报

通过本机环境提供 `APEX_HUB_URL`（如 `https://hub.example.org`）与 `APEX_HUB_TOKEN`。为上报端签发具有 `proposals:write` 权限的内部凭证，按[材料策略](material-policy.md)登记。每张卡使用固定的战队内唯一别名。服务端只允许最初登记的 Agent 或队长凭证更新同名卡片。

在 `npu-smi info` 中找到目标行的 NPU 编号。下例使用 4 号卡，先发一次心跳检查配置，再选择常驻上报或独占上报。

```bash
python3 clients/apex_npu_status.py --device-id 4 --name A-4 --once
python3 clients/apex_npu_status.py --device-id 4 --name A-4
```

独占计时期间，可停止同一张卡的常驻上报，改用下列命令。即使两轮测试之间暂无进程，卡片仍显示该昵称。独占结束后按 Ctrl+C 停止，并恢复上面的常驻命令。

```bash
python3 clients/apex_npu_status.py --device-id 4 --name A-4 --occupant 队员甲
```

## 如何判断状态

- 每次读取本机 `npu-smi info`，只对指定且健康状态为 OK 的 910B 上报。找不到该卡、健康异常、查询失败或超时时跳过心跳。单次执行失败返回非零退出码。
- 默认每隔 30 秒重新采样。Hub 在 90 秒未收到心跳后将卡片标为离线并清空占用显示。
- 未指定昵称时，目标卡的进程表有记录或 AI Core 利用率大于零，显示“占用中（未标注）”。缺少进程表且未测到活动时显示“占用未知”。该状态用于协调跑测，不能保证独占。
- 心跳请求只向 `PUT /api/v1/dashboard/device` 发送 `name` 和 `occupant`。进程名称、PID、机器地址、系统用户名与源码均不随请求体上传。
