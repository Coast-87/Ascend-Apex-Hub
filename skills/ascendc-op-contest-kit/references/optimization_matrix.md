# 昇腾 910B Ascend C 三阶段优化矩阵与失效边界（v2.7）

## 一、第一阶段（0 → 60 分）：四个硬件工作区一次性堵崖

| 硬件工作区 | 典型性能悬崖 | 一步到位的架构解法 | 停手判据 |
| :--- | :--- | :--- | :--- |
| **微秒级小 shape（`<=16 KB`）** | 多核启动底噪、热循环分支、多次 GM 往返放大 2–3x | 输入/输出全驻留 UB（一次搬入、一次搬出）+ 编译期 `if constexpr` + 收缩 `BlockDim=1` | Cold#0 与 Warm 均逼近硬件空核底噪 |
| **中小 shape / 小 Batch** | `outer < coreNum` 致核空转，或过度铺核触发双 AIV 争用 | 二维切核 + 910B4 半核分段曲线（`<=512KB` 控核、`<=8MB` 封顶 20 核、`>8MB` 满 40 核） | 无明显欠核或过核反转 |
| **大张量超 UB 区（`>1 MB`）** | 反复换出、非对齐跨行写放大、串行 MTE | 512B L2 对齐切核 + 32B-block `DataCopy` 快路径 + `EVENT_ID0/1` Ping-Pong 双缓冲 | 读写带宽达 910B 实测上限 80%–90%，0 额外 L2 写 |
| **标量与同步密集区** | 逐元素 `GetValue`、`PipeBarrier<PIPE_ALL>` 扼杀流水 | `Gather`/`Brcb`/掩码替代标量循环、哨兵消边界 `if`、精准 `HardEvent` 配对 | `msprof` 中 MTE 与 Vec 重叠，无明显 Stall 气泡 |

---

## 二、第二阶段（60 → 75 分）：算法与带宽破顶四大硬招

| 手段 | 适用场景 | 核心做法 | 失效边界（何时不灵） |
| :--- | :--- | :--- | :--- |
| **1. 原生内置算子冷/热 X 光对标** | 任何慢于内置或不确定最优核数的场景 | `unset ASCEND_CUSTOM_OPP_PATH` 采原生内置 `msprof`，用 `msprof_xray.py` 对比 Cold#0、Warm、`Scalar(us)` 与 `Block Num` | 内置本身未必全场最优，只用来抓明显悬崖，不当理论上限 |
| **2. 指令族替换与算法降维** | 计算或跨步写受限（如窄行非对齐 MTE3 写撕裂） | 计算域降维（避 `Exp/Ln/Div`）；访存用 `Gather`/`vnchwconv` 或 `leftPad/rightPad + 向量 Or` 转单次 1D 连续写 | 域变换受 FP32 动态范围限制，须在尖锐分布下测回退率 |
| **3. 微秒级“极限减法”** | 主桶处于 `3–10 µs` 微秒级区间 | Cache Line 0（前 32B）打包、静态 `EVENT_ID0`、去冗余循环与包装、严控热核 `.text < 1 KB` | 若主力 Headroom 在大张量，抠 `0.2 µs` 收益微弱 |
| **4. 删死模板 / 拆编译单元** | 代码膨胀导致 Cold#0 L1I miss 飙高或编译逼近 TLE | `guard_check.py --slim-audit` 删死模板、冷路径加 `__attribute__((noinline))`、按位宽/DTYPE 拆分或合并 | 禁止盲砍高频热分支，必须先确认分支权重极低 |

---

## 三、第三阶段 / Stage 3.5（70 → 85+ 分）：框架与微架构 7 大破顶法

> 当业务优化已近地板、触发 **2 轮熔断** 或 `msprof_xray.py` 报出 **`[COLD_SCALAR_GAP]`** 时强制切入：

| # | 破顶武器 | 触发信号 | 核心操作 | 实证收益 / 防坑点 |
| :--- | :--- | :--- | :--- | :--- |
| **0** | **L0 ACLNN 胶水层去 `.AutoContiguous()`** | `build/autogen/aclnn_*.cpp` 含 `NnopbaseGetUnContiguousTensors` / `aclnnContiguous`，且纯核已贴地板 | 单变量移除 `op_host/*_def.cpp` 的 `.AutoContiguous()`，用 `aclrtEventElapsedTime`（200 iters ABBA）验收 | **禁改 `.IgnoreContiguous()`**；若隐藏集含非连续输入触发 `561000` 须回滚 |
| **1** | **空核剥洋葱** | 微核 `Warm` 已快过内置，但线上分卡在 70–75 | 将热核改成纯 `return;`，对比「我方空核 vs 原生完整核」Cold#0 `dur/sc/cycles` | 5 分钟锁定差距来自入口/框架桩还是业务代码，杜绝盲抠 |
| **2** | **单 `.o` 合并（`DataTypeForBinQuery`）** | 字节无关/同位宽算子、编译逼近 280s TLE 或模板受限 | `OpDef` 用 `DataTypeForBinQuery` / `DtypeByte` 将 11 份 `.o` 合并为 1 份（或 4 份） | 编译耗时压至 ~37s，释放 `schMode` 特化预算且减小冷加载开销 |
| **3** | **Zero-TPipe + 裸抽象层** | 小/中核 `aiv_scalar_time` 占比 >35% | 去 `TPipe`/`TQueBind`/`GlobalTensor`/`ListTensorDesc`，裸 UB 基址 + 直接 GM 指针表 + 零拷贝 GM tiling | 小核实测压低 20%–40% 标量开销；**向量核必调 `InitSocState()` 防脏核 `507035`** |
| **4** | **2–3 load `PACK64` 位打包** | 20/40 核大张量 `aiv_scalar_time` 高达 `4–8 µs` | 将全部热参数位打包进 `tilingData` 前 32B 的 2–3 个 `uint64_t`，核内位移解包，消除局部大数组栈溢出 | 消除多核并发读 GM 标量竞争（`0.22–0.48 µs/load`），1–64 MB 实测提速 `1.13x–3.88x` |
| **5** | **512B L2 对齐 + 半核曲线** | `L2Cache` PMU 出现额外写，或 1–4 MB 满核反慢 | 核切分与 UB 槽位对齐 **512B**；910B4（20×2 AIV）1–8 MB 封顶 20 核避双 AIV 争抢 | 消除跨 512B 缓存行写分裂，消灭 `+1000` 级额外 L2 写 |
| **6** | **底层 `dav_c220` 指令与汇编审计** | 常规 Ascend C API 仍慢于原生内置 15%+ | 查 `dav_c220` 头文件直调 `copy_gm_to_ubuf`（避 `align_b8` 微码）、`leftPad/rightPad + Or`；`readelf -sW` / `llvm-objdump` 盯指令数 | `HOT_ELF_DELTA` 严控微核符号净增 `<= +256 B`，守住 16 KB L1I |
| **7** | **4 组深度硬件 PMU 联查** | `PipeUtilization` 看不出和内置的真实差距 | 补采 `Memory`、`L2Cache`、`MemoryUB`、`ResourceConflictRatio` 四组 PMU 对标原生内置 | 一眼定位 UB 有效带宽腰斩、GM 栈溢出与 bank/端口冲突 |
