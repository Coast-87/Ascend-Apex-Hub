// bench_aclnn_template.cpp (v2.4)
// CANN 9.1.0 / Ascend 910B single-card aclnn benchmark template.
//
// HARD RULES ENFORCED BY THIS TEMPLATE:
// 1. One --shape-idx per process: avoids CANN 9.1.0 libnnopbase dynamic-input SIGSEGV.
// 2. Fresh aclOpExecutor per launch: call GetWorkspaceSize() INSIDE every iteration.
// 3. Built-in contamination guard: --builtin aborts if ASCEND_CUSTOM_OPP_PATH is set!
// 4. Three L2 modes: --l2-mode {hot | mid32m | cold256m} (CANNJudge medium shapes often hit L2).
//    Also supports --cold-cache alias (= cold256m) and --warmup 0 for Cold#0 micro measurement.
// 5. Dual timing: Run#0 Cold + Warm Median/P20/IQR + Host GetWorkspaceSize median.
//
// Build example (CANN 9.1.0):
//   g++ -O2 -std=c++17 bench_aclnn_template.cpp \
//     -I${ASCEND_HOME_PATH}/include -I${CUSTOM_OPP_PATH}/op_api/include \
//     -L${ASCEND_HOME_PATH}/lib64 -L${CUSTOM_OPP_PATH}/op_api/lib \
//     -lascendcl -lnnopbase -lopapi -lcust_opapi -o bench_op

#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <random>
#include <string>
#include <vector>

#include "acl/acl.h"
#include "aclnn/acl_meta.h"
// TODO: include custom & builtin headers, e.g.:
// #include "aclnn_my_op.h"
// #include "aclnnop/aclnn_builtin_op.h"

#define ACL_CHECK(expr)                                                      \
  do {                                                                       \
    aclError _ret = (expr);                                                  \
    if (_ret != ACL_SUCCESS) {                                               \
      fprintf(stderr, "[ACL_ERROR] %s failed at %s:%d (code=%d)\n", #expr,   \
              __FILE__, __LINE__, static_cast<int>(_ret));                   \
      std::exit(1);                                                          \
    }                                                                        \
  } while (0)

struct ShapeCase {
  const char* name;
  int64_t dim0;
  int64_t dim1;
  int64_t dim2;
};

static const ShapeCase kCases[] = {
    {"case0_micro",  1,   8,   16},
    {"case1_medium", 32,  64,  128},
    {"case2_large",  256, 128, 1024},
};

static double Percentile(const std::vector<double>& sorted, double p) {
  if (sorted.empty()) return 0.0;
  if (sorted.size() == 1) return sorted[0];
  double k = (sorted.size() - 1) * p;
  size_t f = static_cast<size_t>(std::floor(k));
  size_t c = static_cast<size_t>(std::ceil(k));
  return (f == c) ? sorted[f] : (sorted[f] * (c - k) + sorted[c] * (k - f));
}

static aclTensor* CreateTensor(const std::vector<int64_t>& shape, aclDataType dtype,
                               void** dev_ptr_out, const std::string& fill_mode = "uniform",
                               uint32_t seed = 42) {
  int64_t numel = 1;
  std::vector<int64_t> strides(shape.size(), 1);
  for (int i = static_cast<int>(shape.size()) - 1; i >= 0; --i) {
    strides[i] = numel;
    numel *= shape[i];
  }
  size_t elem_size = (dtype == ACL_FLOAT16 || dtype == ACL_BF16) ? 2 : 4;
  size_t bytes = std::max<size_t>(1, static_cast<size_t>(numel) * elem_size);
  ACL_CHECK(aclrtMalloc(dev_ptr_out, bytes, ACL_MEM_MALLOC_HUGE_FIRST));
  if (fill_mode == "zero" || dtype != ACL_FLOAT) {
    ACL_CHECK(aclrtMemset(*dev_ptr_out, bytes, 0, bytes));
  } else {
    std::mt19937 rng(seed);
    std::uniform_real_distribution<float> dist(fill_mode == "sharp" ? -16.0f : -2.5f,
                                               fill_mode == "sharp" ? 0.0f : 2.5f);
    std::vector<float> host_buf(static_cast<size_t>(numel));
    for (int64_t i = 0; i < numel; ++i) host_buf[static_cast<size_t>(i)] = dist(rng);
    ACL_CHECK(aclrtMemcpy(*dev_ptr_out, bytes, host_buf.data(), bytes, ACL_MEMCPY_HOST_TO_DEVICE));
  }
  return aclCreateTensor(shape.data(), shape.size(), dtype, strides.data(), 0,
                         ACL_FORMAT_ND, shape.data(), shape.size(), *dev_ptr_out);
}

int main(int argc, char** argv) {
  int device_id = 0, shape_idx = 0, warmup = 5, iters = 30;
  bool use_builtin = false;
  std::string l2_mode = "hot";       // hot | mid32m | cold256m
  std::string fill_mode = "uniform"; // uniform | sharp | zero

  for (int i = 1; i < argc; ++i) {
    std::string k = argv[i];
    if (k == "--cold-cache") l2_mode = "cold256m";
    else if (k == "--builtin") use_builtin = true;
    else if (i + 1 < argc) {
      if (k == "--device") device_id = std::atoi(argv[++i]);
      else if (k == "--shape-idx") shape_idx = std::atoi(argv[++i]);
      else if (k == "--warmup") warmup = std::atoi(argv[++i]);
      else if (k == "--iters") iters = std::atoi(argv[++i]);
      else if (k == "--l2-mode") l2_mode = argv[++i];
      else if (k == "--fill-mode") fill_mode = argv[++i];
    }
  }

  // HARD GUARD: Prevent ASCEND_CUSTOM_OPP_PATH from silently hijacking --builtin!
  if (use_builtin) {
    const char* custom_opp = std::getenv("ASCEND_CUSTOM_OPP_PATH");
    if (custom_opp != nullptr && custom_opp[0] != '\0') {
      fprintf(stderr,
              "[FATAL][BUILTIN_CONTAMINATED] --builtin cannot run while ASCEND_CUSTOM_OPP_PATH='%s' is set!\n"
              "Run with `unset ASCEND_CUSTOM_OPP_PATH` to measure true CANN 9.1.0 built-in operator.\n",
              custom_opp);
      return 2;
    }
  }

  const int num_cases = static_cast<int>(sizeof(kCases) / sizeof(kCases[0]));
  if (shape_idx < 0 || shape_idx >= num_cases) {
    fprintf(stderr, "Invalid --shape-idx %d (valid: 0..%d)\n", shape_idx, num_cases - 1);
    return 1;
  }

  ACL_CHECK(aclInit(nullptr));
  ACL_CHECK(aclrtSetDevice(device_id));
  aclrtStream stream = nullptr;
  ACL_CHECK(aclrtCreateStream(&stream));

  const ShapeCase& sc = kCases[shape_idx];
  const std::vector<int64_t> shape = {sc.dim0, sc.dim1, sc.dim2};
  const size_t pair_bytes = std::max<size_t>(1, static_cast<size_t>(sc.dim0) * sc.dim1 * sc.dim2 * sizeof(float) * 2);

  size_t cover_mb = (l2_mode == "cold256m") ? 256 : (l2_mode == "mid32m" ? 32 : 0);
  size_t pool_slots = 1;
  if (cover_mb > 0) {
    size_t target_bytes = cover_mb * 1024ULL * 1024ULL;
    pool_slots = std::min<size_t>(64, std::max<size_t>(2, (target_bytes + pair_bytes - 1) / pair_bytes));
  }
  const bool l2_evicted = (pool_slots * pair_bytes >= 192ULL * 1024ULL * 1024ULL);

  std::vector<void*> in_devs(pool_slots, nullptr), out_devs(pool_slots, nullptr);
  std::vector<aclTensor*> in_tensors(pool_slots, nullptr), out_tensors(pool_slots, nullptr);
  for (size_t s = 0; s < pool_slots; ++s) {
    in_tensors[s] = CreateTensor(shape, ACL_FLOAT, &in_devs[s], fill_mode, 42U + static_cast<uint32_t>(s));
    out_tensors[s] = CreateTensor(shape, ACL_FLOAT, &out_devs[s], "zero", 0U);
  }

  void* workspace_addr = nullptr;
  uint64_t workspace_cap = 0;

  auto run_once = [&](size_t slot, double* host_tiling_us_out) {
    uint64_t ws_size = 0;
    aclOpExecutor* executor = nullptr;
    auto t0 = std::chrono::steady_clock::now();
    // TODO: Replace with aclnn<Op>GetWorkspaceSize (or built-in when use_builtin == true)
    (void)in_tensors[slot]; (void)out_tensors[slot]; (void)executor; (void)use_builtin;
    auto t1 = std::chrono::steady_clock::now();
    if (host_tiling_us_out) *host_tiling_us_out = std::chrono::duration<double, std::micro>(t1 - t0).count();

    if (ws_size > workspace_cap) {
      if (workspace_addr) ACL_CHECK(aclrtFree(workspace_addr));
      ACL_CHECK(aclrtMalloc(&workspace_addr, ws_size, ACL_MEM_MALLOC_HUGE_FIRST));
      workspace_cap = ws_size;
    }
    // TODO: Replace with aclnn<Op>(workspace_addr, ws_size, executor, stream)
  };

  aclrtEvent ev_start = nullptr, ev_end = nullptr;
  ACL_CHECK(aclrtCreateEvent(&ev_start));
  ACL_CHECK(aclrtCreateEvent(&ev_end));

  // Always capture Run#0 Cold BEFORE warmup (critical for <10us micro-kernels)
  double cold_run0_us = 0.0, cold_host_us = 0.0;
  {
    ACL_CHECK(aclrtRecordEvent(ev_start, stream));
    run_once(0, &cold_host_us);
    ACL_CHECK(aclrtRecordEvent(ev_end, stream));
    ACL_CHECK(aclrtSynchronizeEvent(ev_end));
    float ms = 0.0f;
    ACL_CHECK(aclrtEventElapsedTime(&ms, ev_start, ev_end));
    cold_run0_us = static_cast<double>(ms) * 1000.0;
  }

  for (int i = 1; i < warmup; ++i) run_once(static_cast<size_t>(i) % pool_slots, nullptr);
  if (warmup > 1) ACL_CHECK(aclrtSynchronizeStream(stream));

  std::vector<double> dev_us, host_us;
  dev_us.reserve(static_cast<size_t>(iters));
  host_us.reserve(static_cast<size_t>(iters));
  for (int i = 0; i < iters; ++i) {
    size_t slot = static_cast<size_t>(i + warmup) % pool_slots;
    double h_us = 0.0;
    ACL_CHECK(aclrtRecordEvent(ev_start, stream));
    run_once(slot, &h_us);
    ACL_CHECK(aclrtRecordEvent(ev_end, stream));
    ACL_CHECK(aclrtSynchronizeEvent(ev_end));
    float ms = 0.0f;
    ACL_CHECK(aclrtEventElapsedTime(&ms, ev_start, ev_end));
    dev_us.push_back(static_cast<double>(ms) * 1000.0);
    host_us.push_back(h_us);
  }

  std::sort(dev_us.begin(), dev_us.end());
  std::sort(host_us.begin(), host_us.end());
  printf("{\"impl\":\"%s\",\"case\":\"%s\",\"shape_idx\":%d,\"l2_mode\":\"%s\","
         "\"l2_evicted\":%s,\"pool_slots\":%zu,\"cold_run0_us\":%.3f,\"median_us\":%.3f,"
         "\"p20_us\":%.3f,\"iqr_us\":%.3f,\"min_us\":%.3f,\"host_tiling_median_us\":%.3f}\n",
         use_builtin ? "builtin" : "custom", sc.name, shape_idx, l2_mode.c_str(),
         l2_evicted ? "true" : "false", pool_slots, cold_run0_us, Percentile(dev_us, 0.50),
         Percentile(dev_us, 0.20), Percentile(dev_us, 0.75) - Percentile(dev_us, 0.25),
         dev_us.front(), Percentile(host_us, 0.50));

  ACL_CHECK(aclrtDestroyEvent(ev_start));
  ACL_CHECK(aclrtDestroyEvent(ev_end));
  if (workspace_addr) ACL_CHECK(aclrtFree(workspace_addr));
  for (size_t s = 0; s < pool_slots; ++s) {
    aclDestroyTensor(in_tensors[s]);
    aclDestroyTensor(out_tensors[s]);
    ACL_CHECK(aclrtFree(in_devs[s]));
    ACL_CHECK(aclrtFree(out_devs[s]));
  }
  ACL_CHECK(aclrtDestroyStream(stream));
  ACL_CHECK(aclrtResetDevice(device_id));
  ACL_CHECK(aclFinalize());
  return 0;
}
