# Ascend 910B (CANN 9.1.0) 复制即用实战代码库（v2.7）

只保留在 910B4 真机与 CANN 9.1.0 竞赛中经过实证的高效模式与防坑代码。

---

## 1. 安全 Ping-Pong 双缓冲（仅用 `EVENT_ID0` / `EVENT_ID1`）

> **铁律**：910B AIV 硬件只保证 `EVENT_ID0`、`EVENT_ID1` 安全，`EVENT_ID2~7` 会静默失效；`PipeBarrier<PIPE_ALL>` 不保证 MTE↔Scalar 可见性。

```cpp
constexpr event_t kEvIds[2] = {EVENT_ID0, EVENT_ID1};

DataCopy(ubIn[0], gmIn[0], len0);
SetFlag<HardEvent::MTE2_V>(kEvIds[0]);

for (uint32_t i = 0; i < numTiles; ++i) {
  uint32_t cur = i & 1, nxt = cur ^ 1;
  if (i + 1 < numTiles) {
    if (i > 0) WaitFlag<HardEvent::V_MTE2>(kEvIds[nxt]);
    DataCopy(ubIn[nxt], gmIn[(i + 1) * tileLen], nextLen);
    SetFlag<HardEvent::MTE2_V>(kEvIds[nxt]);
  }
  WaitFlag<HardEvent::MTE2_V>(kEvIds[cur]);
  // --- Vector compute on ubIn[cur] -> ubOut[cur] ---
  SetFlag<HardEvent::V_MTE2>(kEvIds[cur]);
  SetFlag<HardEvent::V_MTE3>(kEvIds[cur]);
  WaitFlag<HardEvent::V_MTE3>(kEvIds[cur]);
  DataCopy(gmOut[i * tileLen], ubOut[cur], curLen);
}
```

---

## 2. Zero-TPipe 裸 UB + `InitSocState()` 安全模板（防 `ACL 507035`）

> 去掉 `TPipe` / `TQueBind` / `GlobalTensor` 可省 `20%–40%` 标量开销，但**只要核内调用向量指令（`Gather`/`Or`/`Duplicate`/`Cast` 等），必须在入口调用 `InitSocState()`**，否则在脏 AIV 核上继承异常向量掩码会偶发 `ACL error 507035`。

```cpp
__aicore__ inline void RunZeroPipeVector(GM_ADDR inGm, GM_ADDR outGm,
                                         __gm__ const MyTilingData* t) {
  InitSocState();  // CRITICAL: prevents ACL 507035 on dirty 910B AIV cores!
  __ubuf__ uint8_t* ub0 = reinterpret_cast<__ubuf__ uint8_t*>(0);
  __ubuf__ uint8_t* ub1 = reinterpret_cast<__ubuf__ uint8_t*>(92160); // 90KB Ping-Pong
  // 直接走硬件搬运 + 静态 EVENT_ID0/1，零 TPipe / 零 rodata 加载
  (void)inGm; (void)outGm; (void)t; (void)ub0; (void)ub1;
}
```

---

## 3. 2–3 Load `PACK64` 位打包（专治多核并发 GM 标量竞争）

> **910B4 实测规律**：20/40 核同时读同一 `__gm__` 标量地址时，每次 64-bit load 约耗时 `0.22 / 0.48 µs`。12 次分散读会白烧 `~5 µs` 标量时间。把全部高频热参数位打包进 `tilingData` 前 32B 的 **2–3 个 `uint64_t`**，核内寄存器位移解包：

```cpp
struct MyTilingData {
  uint64_t pack0;  // [63:32] totalBytes_or_rows | [31:0] blockUnits
  uint64_t pack1;  // [63:32] width0             | [31:0] width1_or_stride
  uint64_t pack2;  // [63:32] outerCount         | [31:16] nIn | [15:0] flags
  uint64_t coldMeta[13];  // 冷路径字段放后面，热路径严禁碰
};
static_assert(offsetof(MyTilingData, coldMeta) <= 32, "Hot fields exceeded Cache Line 0!");

// Kernel 入口：仅 2-3 次 64-bit GM load，零 GM 栈拷贝
__gm__ const uint64_t* t64 = reinterpret_cast<__gm__ const uint64_t*>(tiling);
const uint64_t p0 = t64[0];
const uint64_t p1 = t64[1];
const uint32_t blockUnits = static_cast<uint32_t>(p0);
const uint32_t totalBytes = static_cast<uint32_t>(p0 >> 32);
```

---

## 4. 单 `.o` 合并（`DataTypeForBinQuery` 防编译 TLE）

> 字节无关或同位宽等价算子，11 种 dtype 会编译 11 份完全相同的 `.o`（×15 `schMode` 易撞 ~280s 平台 TLE）。在 `op_def.cpp` 启用 `DataTypeForBinQuery`（或按位宽合并）把 11 份压成 1 份，编译直接降至 ~37s 并释放 `schMode` 预算：

```cpp
// 在 op_host/<op>_def.cpp 的 Input/Output 链式声明中：
this->Input("x")
    .ParamType(DYNAMIC)
    .DataType({ge::DT_FLOAT16, ge::DT_FLOAT, ge::DT_BF16, ge::DT_INT8,
               ge::DT_INT16, ge::DT_INT32, ge::DT_INT64,
               ge::DT_UINT8, ge::DT_UINT16, ge::DT_UINT32, ge::DT_UINT64})
    .Format({/* 11x ge::FORMAT_ND */});
// 连续 ND 算子建议省略 .AutoContiguous()（砍掉 aclnn 热调用连续性检查，严禁改成 .IgnoreContiguous()！）
// 若算子内核完全字节无关，可按 CANN 9.1.0 OpDef 接口启用 DataTypeForBinQuery 单 bin 查询（编译前在 npu6 验证 11 dtype 精度全过）
```

---

## 5. 全 32B 对齐 `DataCopy` 快路径 + 2D `DataCopyPad` + 硬件 `ZeroPad+Or`

> `copy_gm_to_ubuf_align_b8` 存在微码开销；**同时满足 GM 指针、长度、步长全部 32B 对齐时**，走 32B-block `DataCopy` 可显著提速（**务必校验 GM 指针本身 32B 对齐，否则易触发平台 Runtime Error**）。
> 窄非对齐多行写出若导致子-32B MTE3 写撕裂，可用 **UB 内 `Gather` / 硬件 `leftPad+rightPad + 向量 Or`** 拼成整块后发单次 1D 连续 MTE3。

```cpp
DataCopyExtParams copyParams{};
copyParams.blockCount = static_cast<uint16_t>(rows);
copyParams.blockLen   = static_cast<uint32_t>(rowBytes);     // 字节数，无需 32B 对齐
copyParams.srcStride  = static_cast<uint32_t>(srcGapBytes);  // GM 行间字节间隔
copyParams.dstStride  = static_cast<uint32_t>(dstGapBlocks); // UB 32B block 间隔
DataCopyPadExtParams<uint8_t> padParams{true, leftPad, rightPad, 0};
DataCopyPad(dstUb, srcGm, copyParams, padParams);
```

---

## 6. `Brcb` 广播 + UB 生命周期复用（Liveness Aliasing）

```cpp
// 一次性把 8 个标量广播成 8x8 block（隐藏在 MTE2 等待窗内，严禁移到 WaitFlag<MTE2_V> 之后）
Brcb(dstBroadUb, srcScalarUb, repeatTimes, BrcbRepeatParams(1, 8));

// 生命周期不重叠的临时 UB 共享同一段地址，腾出空间给双缓冲或缓存行
LocalTensor<float> prevBuf = (cacheRows > 0) ? outputUb[cacheOff] : scratchUb[0];
```

---

## 7. 热调快编宏（`-DFOCUS_MODE`）与空核剥洋葱 / 消融宏（`SKIP_*`）

> 均由 `guard_check.py` 在提交前强制拦截残留。

```cpp
// 空核剥洋葱：把热分支改纯 return; 5 分钟测出 910B4 硬件+框架底噪
#ifdef FOCUS_MODE
  if (TILING_KEY_IS(101)) { RunTargetPath(...); }
#else
  if (TILING_KEY_IS(101)) { RunTargetPath(...); }
  else if (TILING_KEY_IS(102)) { RunOtherPath(...); }
#endif
```

---

## 8. CANN 9.1.0 `msprof` 采集命令（含 4 组深度硬件 PMU）

```bash
# 基础 X 光（必采，测原生内置时务必先 unset ASCEND_CUSTOM_OPP_PATH！）
msprof --application="./bench_op --device 0 --shape-idx 0 --l2-mode mid32m --warmup 3 --iters 15" \
  --output=./prof_custom --aic-metrics=PipeUtilization --task-time=on

# 深度 4 组 PMU 联查（PipeUtilization 看不出和内置的差距时执行）
for m in PipeUtilization Memory L2Cache MemoryUB ResourceConflictRatio; do
  msprof --application="./bench_op --device 0 --shape-idx 1 --l2-mode cold256m --warmup 3 --iters 10" \
    --output=./prof_${m} --aic-metrics=${m} --task-time=on
done

# 核对热核 ELF 符号体积（盯紧微核 .text 字节数）
readelf -sW ./opp_cur/op_impl/ai_core/tbe/kernel/ascend910b/<op>/*.o | grep FUNC
```

---

## 9. 交叉 A/B 测速（RMIT）消除温漂与频率漂移

```bash
# 必须同时切换 ASCEND_CUSTOM_OPP_PATH 与 LD_LIBRARY_PATH，否则 CANN 9.1.0 会静默调同一份 .o
for r in 1 2 3 4 5; do
  if (( r % 2 == 1 )); then
    ASCEND_CUSTOM_OPP_PATH=./opp_old LD_LIBRARY_PATH=./opp_old/op_api/lib:$LD_LIBRARY_PATH ./bench_op --shape-idx 1 --l2-mode mid32m
    ASCEND_CUSTOM_OPP_PATH=./opp_new LD_LIBRARY_PATH=./opp_new/op_api/lib:$LD_LIBRARY_PATH ./bench_op --shape-idx 1 --l2-mode mid32m
  else
    ASCEND_CUSTOM_OPP_PATH=./opp_new LD_LIBRARY_PATH=./opp_new/op_api/lib:$LD_LIBRARY_PATH ./bench_op --shape-idx 1 --l2-mode mid32m
    ASCEND_CUSTOM_OPP_PATH=./opp_old LD_LIBRARY_PATH=./opp_old/op_api/lib:$LD_LIBRARY_PATH ./bench_op --shape-idx 1 --l2-mode mid32m
  fi
done
```

---

## 10. 910B4 / CANN 9.1.0 实测微架构红线速查

1. **`ICachePreLoad(k)` 严禁大于 8**：910B4 单核 L1I 仅 16 KB，实测 `ICachePreLoad(12)` 打爆 L1I 使 miss 从 `7%` 飙至 `24%`（保持 `<= 4`）。
2. **Zero-TPipe 向量核禁 `CreateVecIndex` 且必调 `InitSocState()`**：否则触发 `ACL error 507035`。
3. **L0 ACLNN 胶水层 `.AutoContiguous()` 剔除与 `.IgnoreContiguous()` 禁令**：连续 ND 算子单变量去掉 `op_def` 中的 `.AutoContiguous()` 可直接砍掉 `NnopbaseGetUnContiguousTensors`/`aclnnContiguous` 热路径开销。**严禁替换为 `.IgnoreContiguous()`**；验收须用 `aclrtEventElapsedTime`（200 iters ABBA）而非纯 `msprof`；仅当题目确有非连续/转置/切片输入（`ACL 561000`）时才保留 `.AutoContiguous()`。
4. **512B L2 缓存行对齐**：`>64 KB` 切核与 UB 槽位对齐 512B，避免跨缓存行写分裂导致 `+1000` 级额外 L2 写。
5. **910B4 双 AIV 争用拐点**：`1–8 MB` 封顶半核（20 核）常快于满核（40 核）；`<=16 KB` 锁 1 核。
6. **投机缩放/线性路径必测高 `spread >= 12` 尖锐分布**：防动态范围超 FP32 极限产生 `NaN` 或整轮回退翻倍耗时。
7. **精简容器无 `rsync` 时用 `tar | ssh` + `sha256sum` 核验**，严防旧文件残留测假数据。
