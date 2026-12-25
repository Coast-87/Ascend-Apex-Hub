# 计算前提

Hub 的共享计算以已有 S 模块的版本化规则和快照为准。离线工具只支持明确声明的等权、无附加分、百分制情景。缺规则、点 ID、权重、时窗或同次 TBest 时保留原始值与原因，不用旧公式自动补齐。

[check_score.py](../scripts/check_score.py) 读取本地 JSON。示例输入

```json
{"status":"Pass","score":60,"best":{"a":2},"times":{"a":4},"total_cases":2}
```

运行 `python -B scripts/check_score.py snapshot.json --score-model inverse`。该例公开单点 50，折入总分贡献 25，隐藏余差 35，隐藏均分 70。未指定模型只交付原始读数和缺项。按点名对齐，表内时间必须同单位。

[probe_math.py](../scripts/probe_math.py) 提供 log 和 inverse 两个假设模型。log 采用 100 / (1 + log₁.₅(max(1, time/best)))，inverse 采用 min(100, 100 × best/time)。参考记录检验只比较模型相容性。分级和残分工具使用 log 假设，噪声半宽示例为 0.5 + 0.08 × |读数|，仅供离线敏感性分析，应按同条件重复记录复核。网格范围外的解无法排除。

总分差、实际耗时差和统一参考下的差值分开。封顶可能掩盖回退，窗口、设备或计分规则不同应分开报告。未解释余差不分配给未知组。禁止使用诊断回执代替普通版本的预测反馈。
