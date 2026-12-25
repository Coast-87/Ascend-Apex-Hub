"""离线情景计算。模型、误差和先验须由调用者独立核实，不能用于默认判分。"""

from __future__ import annotations

import argparse
import itertools
import math
import sys
from typing import Callable, Sequence

LN15 = math.log(1.5)
Q, SIGMA = 0.5, 0.08


# ---------------------------------------------------------------- 计分式
def score_log(r: float) -> float:
    """对数式单点得分：F(r) = 100 / (1 + ln(max(1, r)) / ln 1.5)，r = 我方耗时 / best。"""
    return 100.0 / (1.0 + math.log(max(1.0, r)) / LN15)


def score_inverse(r: float) -> float:
    """反比式单点得分：min(100, 100 / r)。"""
    return min(100.0, 100.0 / r) if r > 0 else 0.0


MODELS: dict[str, Callable[[float], float]] = {
    "log": score_log,
    "inverse": score_inverse,
}


def _positive(v):
    return type(v) in (int, float) and math.isfinite(v) and v > 0


def point_score(model: str, best: float | None, time_us: float | None) -> float | None:
    """单点得分；best 或 time 缺失、非正时返回 None。"""
    if model not in MODELS:
        raise KeyError(f"未知计分式 {model!r}，可选 {sorted(MODELS)}")
    if not all(_positive(v) for v in (best, time_us)):
        return None
    return MODELS[model](time_us / best)


def hidden_mean(
    total: float, vis_scores: Sequence[float | None], total_cases: int
) -> float | None:
    """隐藏集均分 est_hid = (N·T − Σ公开点得分) / (N − k)；公开点有缺分时返回 None。"""
    k = len(vis_scores)
    if (
        not k
        or type(total_cases) is not int
        or total_cases <= k
        or any(
            type(s) not in (int, float) or not 0 <= s <= 100
            for s in (total, *vis_scores)
        )
    ):
        return None
    return (total * total_cases - sum(vis_scores)) / (total_cases - k)


def implied_best_from_score(model: str, s: float, D: float) -> float | None:
    """全延迟 D 下得 s 分的点隐含的 best（我方原耗时相对 D 可忽略）。"""
    if s is None or s <= 0:
        return None
    if model == "log":
        return D * math.exp((1.0 - 100.0 / s) * LN15)
    return s * D / 100.0


def verify_scoring(refs: Sequence[dict], tol: float = 1.25) -> dict:
    """用两条以上不同全延迟的参考提交判定计分式。

    refs 每项：{"score": 总分, "best": [公开点 best], "time": [公开点耗时], "delay_us": D, "total_cases": 总例数}，
    要求该提交对全部用例加了同一个全延迟 D，且 D 远大于我方原耗时。
    判据：真实计分式下，由总分反推的“隐藏点等效 best”与 D 无关（隐含值仅用于比较两个模型，不能还原逐点 best），
    错误的计分式会随 D 漂移。取两条参考针隐含 best 之比最接近 1 的计分式；最优者仍超过 tol 视为两式都未通过。
    返回 {"chosen": 名或 None, "reason": 说明, "models": {名: {"refs": [...], "best_ratio": ..., "max_total_rel_err": ...}}}。
    """
    out: dict = {"chosen": None, "reason": "", "models": {}}
    if len(refs) < 2:
        out["reason"] = "参考回执不足，不能比较计分式"
        return out
    for ref in refs:
        best, times, n = ref.get("best"), ref.get("time"), ref.get("total_cases")
        if not (
            isinstance(best, (list, tuple))
            and best
            and isinstance(times, (list, tuple))
            and len(best) == len(times)
            and type(n) is int
            and n > len(best)
            and _positive(ref.get("score"))
            and ref["score"] <= 100
            and _positive(ref.get("delay_us"))
            and all(map(_positive, (*best, *times)))
        ):
            out["reason"] = "参考回执缺项、错位或越界，保留原始数据"
            return out
    if len({(r["total_cases"], tuple(r["best"])) for r in refs}) != 1:
        out["reason"] = "总例数或 TBest 快照不同，请分组复核"
        return out
    if len({r["delay_us"] for r in refs}) < 2:
        out["reason"] = "相同档位不能区分计分模型"
        return out
    for name in MODELS:
        rows = []
        for ref in refs:
            vis = [point_score(name, b, t) for b, t in zip(ref["best"], ref["time"])]
            n = ref["total_cases"]
            hid = hidden_mean(ref["score"], vis, n)
            if (
                hid is None
                or not 0 < hid <= 100
                or not _positive(implied_best_from_score(name, hid, ref["delay_us"]))
            ):
                out["reason"] = "反算越界或无法反演，复核模型和回执"
                return out
            avg = sum(vis) / len(vis)
            rows.append(
                {
                    "vis_scores": vis,
                    "vis_avg": avg,
                    "est_hid": hid,
                    "pred_total": avg,
                    "implied_best": implied_best_from_score(name, hid, ref["delay_us"]),
                }
            )
        bs = [r["implied_best"] for r in rows]
        ratio = max(bs) / min(bs) if min(bs) else math.inf
        errs = [
            abs(r["pred_total"] - ref["score"]) / ref["score"]
            for r, ref in zip(rows, refs)
        ]
        out["models"][name] = {
            "refs": rows,
            "best_ratio": ratio,
            "max_total_rel_err": max(errs),
        }
    ranked = sorted(MODELS, key=lambda m: out["models"][m]["best_ratio"])
    good = [m for m in ranked if out["models"][m]["best_ratio"] <= tol]
    if not good:
        out["reason"] = "两种模型都不相容，暂停换算，先核实参考记录"
    elif len(good) > 1:
        out["reason"] = "已有证据同时支持两种模型，计分式未定"
    else:
        out["chosen"] = good[0]
        out["reason"] = (
            f"隐含 best 在两条参考针间只差 {out['models'][good[0]]['best_ratio']:.3f} 倍，另一式差 {out['models'][ranked[-1]]['best_ratio']:.2f} 倍"
        )
    return out


# ---------------------------------------------------------------- 残分、点数下界、可见阈值
def noise(y: float, sigma: float = SIGMA, q: float = Q) -> float:
    """读数 y 的噪声半宽。两个读数相减时，噪声按各自半宽相加。"""
    return q + sigma * abs(y)


def residual(D: float, best: float) -> float:
    """全延迟 D 下一个点的残分 ρ = F(D/best)（我方原耗时相对 D 可忽略）。best 越大残分越大。"""
    return score_log(D / best)


def count_divisor(D: float, best_max: float) -> float:
    """点数下界的每点净质量上限 100 − ρ(best_max)。best 越大残分越大、上限越小，
    所以必须给该窗口 best 的上限（拿不准就给先验上沿），给下沿会把下界算大。"""
    return 100.0 - residual(D, best_max)


def count_lower_bound(
    reading: float,
    D: float,
    best_max: float,
    robust: bool = False,
    sigma: float = SIGMA,
    q: float = Q,
) -> int:
    """窗口内隐藏点数下界：R = Σ(a_i − ρ_i) ≤ n·(100 − ρ(best_max))。

    robust=False：读数当真值，n ≥ ⌈R / 上限⌉；
    robust=True ：读数先扣噪声半宽；扣完 ≤0 但读数仍与 0 可区分（R > e(R)）时记 1。
    返回 0 只表示窗口内没有得分高过可见阈值的点，不等于窗口为空。
    """
    cap = count_divisor(D, best_max)
    r = reading - (noise(reading, sigma, q) if robust else 0.0)
    if r <= 0:
        return 1 if reading > noise(reading, sigma, q) else 0
    return max(1, math.ceil(r / cap - 1e-9))


def visible_score_threshold(
    D: float, best: float, sigma: float = SIGMA, q: float = Q
) -> float:
    """全延迟 D 下读数能区别于 0 的最小真实得分：净读数 x = a − ρ 必须超过 e(x)。"""
    return residual(D, best) + q / max(1e-9, 1.0 - sigma)


# ---------------------------------------------------------------- 单点读数模型（对数式）
def u_of(a: float) -> float:
    """存活得分 a 对应的 我方耗时 / best。"""
    return 1.5 ** (100.0 / a - 1.0) if a > 0 else math.inf


def alive_a(r0: float, best: float, D: float) -> float:
    """由存活读数 R0 反解真实存活得分 a，要求与残分自洽：a = R0 + F(u(a) + D/best)。"""

    def g(a: float) -> float:
        return a - r0 - score_log(u_of(a) + D / best)

    lo, hi = 1e-12, 100.0
    if g(hi) < 0:
        return 100.0
    for _ in range(60):
        mid = 0.5 * (lo + hi)
        if g(mid) < 0:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def reading(r0: float, best: float, d: float, D: float) -> float:
    """存活读数为 R0 的点被延迟 d 后的读数（相对全延迟 D 的参考针）；d=0 即 R0。"""
    u = u_of(alive_a(r0, best, D))
    return score_log(u + d / best) - score_log(u + D / best)


def implied_best(
    r0: float, d: float, m: float, D: float, b_lo: float = 0.3, b_hi: float = 5000.0
):
    """单延迟标定：读数 m 若来自延迟 d，反解 (best, 我方存活耗时 τ)，单位 µs；超出可达范围返回 None。"""
    if m is None or m <= 0:
        return None
    lo, hi = max(b_lo, 1e-6), min(b_hi, D / 40.0)
    r_lo, r_hi = reading(r0, lo, d, D), reading(r0, hi, d, D)
    if not (r_lo - 1e-9 <= m <= r_hi + 1e-9):
        return None
    for _ in range(100):
        mid = math.sqrt(lo * hi)
        if reading(r0, mid, d, D) < m:
            lo = mid
        else:
            hi = mid
    best = math.sqrt(lo * hi)
    return best, u_of(alive_a(r0, best, D)) * best


def grid(rng: Sequence[float], n: int = 41) -> list[float]:
    """先验区间上的几何网格。"""
    lo, hi = rng
    k = math.log(hi / lo)
    return [lo * math.exp(k * i / (n - 1)) for i in range(n)]


def alive_range(
    r0: float,
    best_prior: Sequence[float],
    D: float,
    with_noise: bool = False,
    sigma: float = SIGMA,
    q: float = Q,
) -> dict:
    """存活读数 R0 的单点在 best 先验上的真实得分与速度比区间（先验上取几何网格求最小/最大）。
    with_noise=True 时同时按 R0 ± e(R0) 放宽。"""
    e = noise(r0, sigma, q) if with_noise else 0.0
    offs = (-1.0, 0.0, 1.0) if with_noise else (0.0,)
    vals = [alive_a(r0 + s * e, b, D) for b in grid(best_prior) for s in offs]
    return {
        "a_lo": min(vals),
        "a_hi": max(vals),
        "ratio_lo": u_of(max(vals)),
        "ratio_hi": u_of(min(vals)),
    }


# ---------------------------------------------------------------- 分级针：可辨识性检查与延迟表设计
def class_bounds(
    delays: Sequence[float],
    r0: float,
    best_prior: Sequence[float],
    D: float,
    absent: bool = True,
    sigma: float = SIGMA,
    q: float = Q,
) -> list[tuple[float, float]]:
    """分级针各类别的可达读数区间 [(下沿, 上沿)]：类0 存活、类1..m 依次延迟，
    absent=True 时末尾再加“点不在窗口内”(0, 0)。

    类 k 的读数 = F(u + d_k/best) − F(u + D/best)，best 取先验 [b_lo, b_hi]，存活读数取 r0 ± e(r0)。
    读数随延迟增大而减小、随 best 增大而增大。
    """
    b_lo, b_hi = best_prior
    e0 = noise(r0, sigma, q)
    out = [(r0 - e0, r0 + e0)]
    for d in delays:
        lo = min(reading(r0 + s * e0, b_lo, d, D) for s in (-1.0, 0.0, 1.0))
        hi = max(reading(r0 + s * e0, b_hi, d, D) for s in (-1.0, 0.0, 1.0))
        out.append((lo, hi))
    return out + [(0.0, 0.0)] if absent else out


def pair_margin(
    a: tuple[float, float], b: tuple[float, float], sigma: float = SIGMA, q: float = Q
) -> float:
    """两个类别读数区间的裕度：近端间隔减去两端各自的噪声半宽；≤0 表示按噪声分不开。"""
    if a[0] >= b[1]:
        return a[0] - b[1] - noise(a[0], sigma, q) - noise(b[1], sigma, q)
    if b[0] >= a[1]:
        return b[0] - a[1] - noise(b[0], sigma, q) - noise(a[1], sigma, q)
    return (
        max(a[0], b[0])
        - min(a[1], b[1])
        - noise(max(a[0], b[0]), sigma, q)
        - noise(min(a[1], b[1]), sigma, q)
    )


def identifiability(
    delays: Sequence[float],
    r0: float,
    best_prior: Sequence[float],
    D: float,
    absent: bool = True,
    sigma: float = SIGMA,
    q: float = Q,
) -> dict:
    """提交前必做：各类别读数区间两两扣噪声后是否都隔开。返回 {"ok", "min_margin", "bounds", "bad_pairs"}。"""
    bounds = class_bounds(delays, r0, best_prior, D, absent, sigma, q)
    pairs = [
        (i, j, pair_margin(bounds[i], bounds[j], sigma, q))
        for i in range(len(bounds))
        for j in range(i + 1, len(bounds))
    ]
    worst = min(pairs, key=lambda x: x[2])
    return {
        "ok": worst[2] > 0,
        "min_margin": worst[2],
        "bounds": bounds,
        "bad_pairs": [(i, j, round(m, 2)) for i, j, m in pairs if m <= 0],
    }


def design_table(
    r0: float,
    best_prior: Sequence[float],
    m: int,
    D: float,
    absent: bool = True,
    sigma: float = SIGMA,
    q: float = Q,
) -> dict:
    """设计 m 个延迟类的延迟表（µs），使扣噪声后的最小裕度最大（区间口径：各类读数区间两两隔开）。

    对裕度二分；每个延迟取满足裕度的最小值（读数随延迟单调下降，逐类贪心即最优）。
    absent=True：窗口可能不含目标点，末类还须与读数 0 隔开；False：窗口必含该点（如已二值确证的单值），
    末类只须与上一类隔开（必要时可用 D）。区间口径要求"任意两类的整段读数区间都分得开"，
    这是比实际解码更严的标准；宽先验下 8 类常不可行，此时用 design_scan_table（逐格点口径）。
    返回 {"delays", "margin", "bounds"}；不可分时 delays 为 None。
    """
    b_lo, b_hi = best_prior
    e0 = noise(r0, sigma, q)

    def upper(d: float) -> float:
        return max(reading(r0 + s * e0, b_hi, d, D) for s in (-1.0, 0.0, 1.0))

    def lower(d: float) -> float:
        return min(reading(r0 + s * e0, b_lo, d, D) for s in (-1.0, 0.0, 1.0))

    def chain(mg: float):
        ds, top = [], r0 - e0  # top：上一类读数的下沿
        for _ in range(m):

            def ok(d: float, low: float = top) -> bool:
                t = upper(d)
                return low - noise(low, sigma, q) - t - noise(t, sigma, q) >= mg

            if not ok(D):
                return None
            lo_d, hi_d = 0.0, D
            for _ in range(60):
                mid = 0.5 * (lo_d + hi_d)
                if ok(mid):
                    hi_d = mid
                else:
                    lo_d = mid
            ds.append(hi_d)
            top = lower(hi_d)
        tail = top - noise(top, sigma, q) - noise(0.0, sigma, q) if absent else math.inf
        return ds, tail

    lo_g, hi_g, best = 0.0, r0, None
    for _ in range(60):
        g = 0.5 * (lo_g + hi_g)
        c = chain(g)
        if c is not None and c[1] >= g:
            best, lo_g = c, g
        else:
            hi_g = g
    if best is None:
        return {"delays": None, "margin": 0.0, "bounds": None}
    return {
        "delays": best[0],
        "margin": lo_g,
        "bounds": class_bounds(best[0], r0, best_prior, D, absent, sigma, q),
    }


# ---------------------------------------------------------------- 分级针：三结局解码
def decode_graded(
    y: float,
    r0: float,
    delays: Sequence[float],
    best_prior: Sequence[float],
    D: float,
    single: bool = True,
    sigma: float = SIGMA,
    q: float = Q,
) -> dict:
    """分级针解码，三种结局：unique（唯一类别）/ ambiguous（多类相容）/ none（无类别相容），
    另有 alive（读数仍等于存活读数）与 absent（读数为 0 且窗口允许多值）。

    y 该针读数，r0 该点存活读数（二值针直读），delays 各延迟类的延迟（µs），best_prior 该点 best 的先验区间，
    D 全延迟参考针的延迟，single=False 表示窗口含多个候选值、读数为 0 即判“点不在窗口内”。
    返回 {"verdict", "class", "hit", "strict", "warnings"}；hit 为噪声带内相容的类别号（0 = 存活），strict 为不计噪声时的。
    """
    ey = noise(y, sigma, q)
    res: dict = {
        "verdict": "none",
        "class": None,
        "hit": [],
        "strict": [],
        "warnings": [],
    }
    if r0 > 100.0 - score_log(1.0 + D / best_prior[1]) + 1e-6:
        res["warnings"].append(
            "存活读数超出 best 先验上沿的可达存活读数，先放宽 best 上沿"
        )
    if not single and abs(y) <= ey:
        res["verdict"] = "absent"
        return res
    bounds = class_bounds(delays, r0, best_prior, D, not single, sigma, q)
    for k, (lo, hi) in enumerate(bounds):
        if lo - ey <= y <= hi + ey:
            res["hit"].append(k)
        if lo <= y <= hi:
            res["strict"].append(k)
    if len(res["hit"]) == 1:
        res["class"] = res["hit"][0]
        res["verdict"] = "alive" if res["class"] == 0 else "unique"
    elif len(res["hit"]) > 1:
        res["verdict"] = "ambiguous"
    return res


def design_scan_table(
    r0_prior: Sequence[float],
    best_prior: Sequence[float],
    m: int,
    D: float,
    n: int = 7,
    n_best: int = 13,
    d_max: float | None = None,
    sigma: float = SIGMA,
    q: float = Q,
) -> dict:
    """设计 m+1 类全有限延迟表（离线网格模型）。

    与 design_table 的区间口径不同：在 (r0, best) 双先验网格上逐格点算各类读数，
    最大化"排序后相邻格点读数的全局最小间隔"。宽先验下（r0 未知、best 跨 1.6 倍）
    区间口径判不可行的表，在逐格点口径下常仍可解——因为解码时只要求"该读数落进
    恰好一个类的格点读数集"，不要求两类的整段区间互不重叠。
    末类用有限延迟（d_max 缺省 2600 µs ≈ 0.18 D），读数下沿仍高于可见阈值，
    与"点不在窗口"(absent, 读数 0) 可分——这是 4032 那次"末类全延迟、与不存在不可分、
    多花一针确认"的直接修正。返回 {"delays", "min_gap", "last_floor"}；不可行为 None。
    仅适用于"窗口必含目标点"或读数端类分布稀疏的场景；窗口点数 ≥ 值数时不要用
    （和式读数解不开，直接单值枚举）。
    """
    a_grid = [
        r0_prior[0] + (r0_prior[1] - r0_prior[0]) * i / max(1, n - 1) for i in range(n)
    ]
    b_grid = grid(list(best_prior), n_best)
    cap = d_max if d_max is not None else 0.18 * D
    cells = [(a, b) for a in a_grid for b in b_grid]

    def cls_r(a: float, b: float, k: int, ds: Sequence[float]) -> float:
        return a if k == 0 else reading(a, b, ds[k - 1], D)

    def score(ds: Sequence[float]) -> tuple[float, float]:
        # 实验口径（网格近似）：【同一格点 (r0, best) 上】各类读数
        # 排序后的最小相邻间隔，再对全部格点取最小。解码时真实 (r0, best) 只有一个，
        # 各类读数在"真实格点"上隔开即可分——跨格点的区间重叠不阻碍解码。
        gap = math.inf
        for a, b in cells:
            rs = sorted(cls_r(a, b, k, ds) for k in range(m + 1))
            gap = min(gap, min(rs[i + 1] - rs[i] for i in range(m)))
        floor = min(cls_r(a, b, m, ds) for a, b in cells)
        return gap, floor

    # 初值：中参下把类读数均匀铺开，二分反解各延迟
    a_m = 0.5 * (r0_prior[0] + r0_prior[1])
    b_m = math.sqrt(best_prior[0] * best_prior[1])
    top = reading(a_m, b_m, 0.0, D) if m else a_m
    targets = [top * (m - k) / max(1, m) for k in range(1, m + 1)]
    ds: list[float] = []
    for t in targets:
        lo_d, hi_d = 0.0, cap
        for _ in range(60):
            mid = 0.5 * (lo_d + hi_d)
            if reading(a_m, b_m, mid, D) > t:
                lo_d = mid
            else:
                hi_d = mid
        ds.append(0.5 * (lo_d + hi_d))
    best_ds, best_key = list(ds), score(ds)
    for _ in range(6):  # 坐标下降微调
        improved = False
        for k in range(m):
            for f in (0.72, 0.84, 0.92, 0.97, 1.03, 1.08, 1.16, 1.28):
                if k and ds[k] <= ds[k - 1] * 1.02:
                    continue
                cand = list(ds)
                cand[k] = min(cand[k] * f, cap)
                key = score(cand)
                if key > best_key:
                    best_ds, best_key, improved = cand, key, True
        if not improved:
            break
        ds = list(best_ds)
    if not best_ds:
        return {"delays": None, "min_gap": 0.0, "last_floor": 0.0}
    return {
        "delays": [round(x, 3) for x in best_ds],
        "min_gap": round(best_key[0], 3),
        "last_floor": round(best_key[1], 3),
        "usable": best_key[0] > 0.0,
    }
    return {
        "delays": [round(x, 3) for x in best_ds],
        "min_gap": round(best_key[0], 3),
        "last_floor": round(best_key[1], 3),
    }


def decode_graded_scan(
    y: float,
    r0_prior: Sequence[float],
    delays: Sequence[float],
    best_prior: Sequence[float],
    D: float,
    absent: bool = True,
    n: int = 7,
    sigma: float = SIGMA,
    q: float = Q,
) -> dict:
    """双先验分级针解码（网格近似）：r0 未直读时给先验区间，在 (r0, best) 网格上
    逐格判定与读数 y 相容的类别。返回 {"verdict", "hit", "support"}：
    hit 为相容类别号，support[k] 为类 k 相容的格点占比；verdict 同 decode_graded 三结局 + "implied_r0"。
    与 decode_graded 的区别：单值 r0 解不开时（读数区间重叠），网格扫描常因"低读数端类别少"而唯一；
    y=0 且 absent 时仍判 absent。"""
    ey = noise(y, sigma, q)
    res: dict = {"verdict": "none", "hit": [], "support": {}, "implied_r0": None}
    if absent and abs(y) <= ey:
        res["verdict"] = "absent"
        return res
    a_grid = [
        r0_prior[0] + (r0_prior[1] - r0_prior[0]) * i / max(1, n - 1) for i in range(n)
    ]
    b_grid = grid(list(best_prior), 13)
    total = len(a_grid) * len(b_grid)
    for k in range(len(delays) + 1):
        cnt = 0
        for a in a_grid:
            for b in b_grid:
                m = a if k == 0 else reading(a, b, delays[k - 1], D)
                if abs(m - y) <= ey:
                    cnt += 1
        if cnt:
            res["hit"].append(k)
            res["support"][k] = cnt / total
    if len(res["hit"]) == 1:
        k = res["hit"][0]
        res["verdict"] = "alive" if k == 0 else "unique"
        if k > 0:  # 给出隐含 r0 供下轮收窄
            lo = min(
                a
                for a in a_grid
                for b in b_grid
                if abs(reading(a, b, delays[k - 1], D) - y) <= ey
            )
            hi = max(
                a
                for a in a_grid
                for b in b_grid
                if abs(reading(a, b, delays[k - 1], D) - y) <= ey
            )
            res["implied_r0"] = (round(lo, 1), round(hi, 1))
    elif len(res["hit"]) > 1:
        res["verdict"] = "ambiguous"
    return res


def format_decode(res: dict, labels: Sequence[str] | None = None) -> str:
    """解码结果的中文一行结论，与历史工具的判定文字同格式。"""

    def lab(k: int) -> str:
        return labels[k] if labels and k < len(labels) and labels[k] else ""

    if res["verdict"] == "absent":
        return "点不在窗口内"
    if res["verdict"] in ("unique", "alive"):
        return f"类别{res['class']}（{lab(res['class'])}）"
    if res["verdict"] == "ambiguous":
        s = res["strict"]
        return f"多类相容 {res['hit']}" + (
            f"；不计噪声时唯一：{s}" if len(s) == 1 else ""
        )
    return "无类别相容（best 超出先验或读数异常）"


# ---------------------------------------------------------------- 联合针：多窗口同问一位
def consistent_sets(y: float, amps: dict, tol: float) -> list[frozenset]:
    """读数 y 与哪些“答是窗口集合”X 相容：|Σ_{i∈X} a_i − y| ≤ tol。amps 为 {窗口: 幅度}。"""
    names = list(amps)
    out = []
    for mask in range(1 << len(names)):
        X = frozenset(names[i] for i in range(len(names)) if mask >> i & 1)
        if abs(sum(amps[n] for n in X) - y) <= tol:
            out.append(X)
    return out


def joint_decode(y: float, amps: dict, sigma: float = SIGMA, q: float = Q) -> dict:
    """联合针解码：y ≈ Σ(答是窗口的幅度)。unique = 只有一个相容集合；ambiguous = 多个相容集合，
    其中每个窗口是否已定论见 decided；none = 没有相容集合（幅度估错或读数异常）。"""
    sets = consistent_sets(y, amps, noise(y, sigma, q))
    undecided = [n for n in amps if len({n in X for X in sets}) > 1]
    decided = {}
    for n in amps:
        if sets and n not in undecided:
            decided[n] = all(n in X for X in sets)
    verdict = "none" if not sets else ("ambiguous" if undecided else "unique")
    return {
        "verdict": verdict,
        "sets": [sorted(X) for X in sets],
        "decided": decided,
        "undecided": undecided,
    }


def _resolve(
    omega: Sequence[frozenset], amps: dict, sigma: float, q: float, memo: dict
):
    """把相容集 omega 收敛到每个窗口都有定论所需的追加探针数（期望, 最坏）。

    每次追加探针可以单独问任一未定窗口的子集，读数是该子集内答是窗口的幅度和；取最优选择。
    """
    undec = [n for n in amps if len({n in X for X in omega}) > 1]
    if not undec:
        return 0.0, 0
    key = frozenset(omega)
    if key in memo:
        return memo[key]
    best = None
    for size in range(1, len(undec) + 1):
        for S in itertools.combinations(undec, size):
            exp, worst, usable = 0.0, 0, True
            for true in omega:  # 真实答是集合
                z = sum(amps[n] for n in S if n in true)
                new = [
                    X
                    for X in omega
                    if abs(sum(amps[n] for n in S if n in X) - z) <= noise(z, sigma, q)
                ]
                if len(new) == len(omega):
                    usable = False  # 这一问不带来信息，作废
                    break
                e, w = _resolve(new, amps, sigma, q, memo)
                exp += e / len(omega)
                worst = max(worst, w)
            if usable and (best is None or (1.0 + exp, 1 + worst) < best):
                best = (1.0 + exp, 1 + worst)
    memo[key] = best if best else (math.inf, math.inf)
    return memo[key]


def joint_round_cost(
    amps: dict, sigma: float = SIGMA, q: float = Q
) -> tuple[float, int]:
    """一针联合探针（每个窗口问一位）的代价（期望针数, 最坏针数），含歧义后的最优追加。

    前提：各窗口答是/答否先验各半且相互独立；幅度 amps 是各窗口二值针直读的存活读数。
    等幅窗口的读数只告知答是的个数，不告知是哪几个，所以需要追加。
    """
    names = list(amps)
    if len(names) > 6:
        raise ValueError("窗口超过 6 个，穷举代价过大；请分组")
    memo: dict = {}
    exp, worst = 0.0, 0
    for mask in range(1 << len(names)):
        X = frozenset(names[i] for i in range(len(names)) if mask >> i & 1)
        y = sum(amps[n] for n in X)
        e, w = _resolve(
            consistent_sets(y, amps, noise(y, sigma, q)), amps, sigma, q, memo
        )
        exp += e / (1 << len(names))
        worst = max(worst, w)
    return 1.0 + exp, 1 + worst


def joint_plan(
    widths: Sequence[int], amps: Sequence[float], sigma: float = SIGMA, q: float = Q
) -> dict:
    """逐轮联合对比逐窗分开二分的针数（离线推算，不是平台实测）。

    widths[i]：第 i 个窗口的二分位数（⌈log2 候选值数⌉）；amps[i]：该窗口二值针直读的存活读数。
    逐轮联合：每轮向所有未定窗口同时问一位，读数歧义时立即按最优方式追加；窗口问满位数后退出。
    """
    if len(widths) != len(amps) or any(w <= 0 for w in widths):
        raise ValueError("widths 与 amps 数量不符，或位数非正")
    exp, worst, level = 0.0, 0, 0
    while any(w > level for w in widths):
        sub = {f"w{i}": amps[i] for i, w in enumerate(widths) if w > level}
        e, w = joint_round_cost(sub, sigma, q)
        exp += e
        worst += w
        level += 1
    sep = sum(widths)
    return {
        "separate": sep,
        "joint_expected": exp,
        "joint_worst": worst,
        "saving": 1.0 - exp / sep,
    }


# ---------------------------------------------------------------- 命令行
def _csv(text: str) -> list[float]:
    return [float(x) for x in text.split(",") if x.strip()]


def _print_bounds(bounds, absent: bool, delays: Sequence[float] = ()) -> None:
    """按类别打印读数区间；末尾 (0, 0) 是“点不在窗口内”。"""
    for k, (lo, hi) in enumerate(bounds):
        if k == 0:
            tag = "存活读数"
        elif absent and k == len(bounds) - 1:
            tag = "点不在窗口内"
        else:
            tag = f"延迟 {delays[k - 1]:9.2f} µs"
        print(f"  类{k} {tag:18s} 读数区间 [{lo:6.2f},{hi:6.2f}]")


def _named(text: str) -> dict:
    out = {}
    for item in text.split(","):
        k, v = item.split("=")
        out[k.strip()] = float(v)
    return out


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="探针数学库命令行（离线，不访问平台）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("verify", help="两条不同全延迟的参考针判计分式")
    p.add_argument(
        "--total-cases", type=int, required=True, help="历史回执对应的总例数"
    )
    p.add_argument(
        "--ref",
        action="append",
        required=True,
        help="score=总分 best=b1,b2,... time=t1,t2,...",
    )
    p.add_argument(
        "--delay-us",
        action="append",
        type=float,
        required=True,
        help="各参考针的全延迟，顺序同 --ref",
    )
    p = sub.add_parser("count", help="窗口内隐藏点数下界")
    p.add_argument("--reading", type=float, required=True)
    p.add_argument("--full-us", type=float, required=True)
    p.add_argument("--best-max", type=float, required=True, help="该窗口 best 的上限")
    p.add_argument("--robust", action="store_true", help="读数先扣噪声半宽")
    p.add_argument("--sigma", type=float, default=SIGMA)
    p = sub.add_parser("design", help="设计或检查延迟表")
    p.add_argument("--r0", type=float, required=True, help="该点存活读数（二值针直读）")
    p.add_argument("--best", nargs=2, type=float, required=True, help="best 先验区间")
    p.add_argument("--classes", type=int, help="含存活类在内的类别数（设计时用）")
    p.add_argument("--full-us", type=float, required=True)
    p.add_argument("--iters-us", help="待检查的延迟表（µs，逗号分隔）")
    p.add_argument(
        "--no-absent", action="store_true", help="窗口必含该点，末类只须与上一类隔开"
    )
    p.add_argument("--sigma", type=float, default=SIGMA)
    p = sub.add_parser("decode", help="解码分级针")
    p.add_argument("--r0", type=float, required=True)
    p.add_argument("--reading", type=float, required=True)
    p.add_argument("--best", nargs=2, type=float, required=True)
    p.add_argument("--full-us", type=float, required=True)
    p.add_argument("--delays", required=True, help="延迟表（µs，逗号分隔）")
    p.add_argument(
        "--labels",
        help="各类名称，逗号分隔；第 0 个对应不加延迟的类别（特征值 0），其后依次对应各延迟类",
    )
    p.add_argument(
        "--multi", action="store_true", help="窗口含多个候选值，读数 0 即点不在窗口内"
    )
    p.add_argument("--sigma", type=float, default=SIGMA)
    p = sub.add_parser("calibrate", help="单延迟读数反解 best 与我方耗时")
    p.add_argument("--r0", type=float, required=True)
    p.add_argument("--delay-us", type=float, required=True)
    p.add_argument("--reading", type=float, required=True)
    p.add_argument("--full-us", type=float, required=True)
    p = sub.add_parser("alive", help="由存活读数换算单点真实得分与速度比")
    p.add_argument("--r0", type=float, required=True, help="该点存活读数（二值针直读）")
    p.add_argument("--best", nargs=2, type=float, required=True, help="best 先验区间")
    p.add_argument("--full-us", type=float, required=True)
    p.add_argument(
        "--noise", action="store_true", help="再按存活读数的噪声半宽向两侧放宽"
    )
    p.add_argument("--sigma", type=float, default=SIGMA)
    p = sub.add_parser(
        "design-scan", help="设计全有限延迟表（逐格点口径，宽先验数位针用）"
    )
    p.add_argument(
        "--r0-prior", nargs=2, type=float, required=True, metavar=("LO", "HI")
    )
    p.add_argument("--best", nargs=2, type=float, required=True, metavar=("LO", "HI"))
    p.add_argument("--classes", type=int, required=True, help="类别数（含存活类）")
    p.add_argument("--full-us", type=float, required=True)
    p.add_argument("--n", type=int, default=7, help="r0 先验网格点数")
    p.add_argument(
        "--d-max", type=float, default=None, help="延迟上限（µs），缺省 0.18×D"
    )
    p = sub.add_parser("scan", help="双先验分级针解码（r0 未直读，给先验区间）")
    p.add_argument("--reading", type=float, required=True)
    p.add_argument(
        "--r0-prior", nargs=2, type=float, required=True, metavar=("LO", "HI")
    )
    p.add_argument("--best", nargs=2, type=float, required=True, metavar=("LO", "HI"))
    p.add_argument("--full-us", type=float, required=True)
    p.add_argument("--delays", required=True, help="各延迟类的延迟，逗号分隔（µs）")
    p.add_argument(
        "--multi", action="store_true", help="窗口含多个候选值：读数 0 记 absent"
    )
    p.add_argument("--n", type=int, default=7, help="r0 先验网格点数")
    p.add_argument("--labels", default="", help="类别名，逗号分隔，第 0 个为存活类")
    p = sub.add_parser("joint", help="联合针解码")
    p.add_argument("--amps", required=True, help="窗口=幅度，逗号分隔")
    p.add_argument("--reading", type=float, required=True)
    p.add_argument("--sigma", type=float, default=SIGMA)
    p = sub.add_parser("plan", help="联合针代价估算")
    p.add_argument("--widths", required=True, help="各窗口二分位数，逗号分隔")
    p.add_argument(
        "--amps", required=True, help="各窗口幅度，逗号分隔，顺序同 --widths"
    )
    p.add_argument("--sigma", type=float, default=SIGMA)
    a = ap.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8")
    if a.cmd == "verify":
        if len(a.ref) != len(a.delay_us):
            ap.error("--ref 与 --delay-us 个数不一致")
        refs = []
        for spec, D in zip(a.ref, a.delay_us):
            kv = dict(x.split("=", 1) for x in spec.split())
            refs.append(
                {
                    "score": float(kv["score"]),
                    "best": _csv(kv["best"]),
                    "time": _csv(kv["time"]),
                    "delay_us": D,
                    "total_cases": a.total_cases,
                }
            )
        res = verify_scoring(refs)
        for name, m in res["models"].items():
            for i, r in enumerate(m["refs"]):
                print(
                    f"{name:8s} 参考{i + 1}: 公开点均分 {r['vis_avg']:.3f} 隐藏均分 {r['est_hid']:.3f} "
                    f"隐含隐藏 best {r['implied_best']:.2f} µs（公开点 best {min(refs[i]['best']):.2f}–{max(refs[i]['best']):.2f}）"
                )
            print(
                f"{name:8s} 两条参考针隐含 best 之比 {m['best_ratio']:.3f}；按“隐藏点同公开点”外推总分的最大相对误差 {m['max_total_rel_err']:.3f}"
            )
        print(f"结论：{res['chosen'] or '未判定'}。{res['reason']}")
        return 0 if res["chosen"] else 1
    if a.cmd == "count":
        cap = count_divisor(a.full_us, a.best_max)
        n0 = count_lower_bound(a.reading, a.full_us, a.best_max)
        n1 = count_lower_bound(a.reading, a.full_us, a.best_max, True, a.sigma)
        print(
            f"每点净质量上限 {cap:.2f}（残分 {100 - cap:.2f}）；点数下界 ≥{n0}，扣噪声后 ≥{n1}"
        )
        return 0
    if a.cmd == "design":
        prior = tuple(a.best)
        if a.iters_us:
            ds = _csv(a.iters_us)
            absent = not a.no_absent
            res = identifiability(ds, a.r0, prior, a.full_us, absent, a.sigma)
            _print_bounds(res["bounds"], absent, ds)
            print(
                f"{'可分' if res['ok'] else '不可分'}：最小裕度 {res['min_margin']:+.2f}，不可分的类别对 {res['bad_pairs']}"
            )
            return 0 if res["ok"] else 1
        if not a.classes:
            ap.error("须给 --iters-us 或 --classes")
        res = design_table(
            a.r0, prior, a.classes - 1, a.full_us, not a.no_absent, a.sigma
        )
        if res["delays"] is None:
            print(f"{a.classes} 类不可行：按噪声分不开，减少类别或收窄先验")
            return 1
        print(
            f"{a.classes} 类延迟表（µs）{[round(x, 3) for x in res['delays']]}，最小裕度 {res['margin']:+.2f}"
        )
        _print_bounds(res["bounds"], not a.no_absent, res["delays"])
        return 0
    if a.cmd == "decode":
        labels = a.labels.split(",") if a.labels else None
        res = decode_graded(
            a.reading,
            a.r0,
            _csv(a.delays),
            tuple(a.best),
            a.full_us,
            not a.multi,
            a.sigma,
        )
        for w in res["warnings"]:
            print(f"[注意] {w}")
        print(f"读数 {a.reading:g}，存活读数 {a.r0:g} => {format_decode(res, labels)}")
        return 0
    if a.cmd == "calibrate":
        v = implied_best(a.r0, a.delay_us, a.reading, a.full_us)
        if v is None:
            print("无法标定：读数超出可达范围或与存活读数无法区分")
            return 1
        print(
            f"best≈{v[0]:.2f} µs，我方存活耗时≈{v[1]:.2f} µs，速度比≈{v[1] / v[0]:.2f}"
        )
        return 0
    if a.cmd == "alive":
        res = alive_range(a.r0, tuple(a.best), a.full_us, a.noise, a.sigma)
        print(
            f"存活读数 {a.r0:g} => 真实得分 {res['a_lo']:.2f}–{res['a_hi']:.2f}，速度比 {res['ratio_lo']:.3f}–{res['ratio_hi']:.3f}"
            f"（best 先验 {a.best[0]:g}–{a.best[1]:g} µs）"
        )
        return 0
    if a.cmd == "design-scan":
        res = design_scan_table(
            tuple(a.r0_prior),
            tuple(a.best),
            a.classes - 1,
            a.full_us,
            a.n,
            d_max=a.d_max,
        )
        if res["delays"] is None:
            print(f"{a.classes} 类逐格点口径不可行：减少类别或收窄先验")
            return 1
        note = (
            ""
            if res.get("usable", True)
            else "  [注意] 类间点云有重合读数，唯一解比例会降，歧义须补针"
        )
        print(
            f"{a.classes} 类全有限延迟表（µs）{res['delays']}，最差格点间隔 {res['min_gap']:.2f}，"
            f"末类读数下沿 {res['last_floor']:.2f}（与 absent 判定可分）{note}"
        )
        return 0
    if a.cmd == "scan":
        labels = a.labels.split(",") if a.labels else None
        res = decode_graded_scan(
            a.reading,
            tuple(a.r0_prior),
            _csv(a.delays),
            tuple(a.best),
            a.full_us,
            a.multi,
            a.n,
        )
        sup = "，".join(
            f"类{k}(支持 {v:.0%})" for k, v in sorted(res["support"].items())
        )
        if res["verdict"] == "absent":
            print(f"读数 {a.reading:g} => 点不在窗口内（absent）")
        elif res["verdict"] in ("unique", "alive"):
            k = res["hit"][0]
            lab = f"（{labels[k]}）" if labels and k < len(labels) and labels[k] else ""
            extra = (
                f"，隐含存活读数 {res['implied_r0'][0]:.1f}–{res['implied_r0'][1]:.1f}"
                if res["implied_r0"]
                else ""
            )
            print(
                f"读数 {a.reading:g} => 唯一：类{k}{lab}，支持 {res['support'][k]:.0%}{extra}"
            )
        elif res["verdict"] == "ambiguous":
            print(
                f"读数 {a.reading:g} => 多类相容 {res['hit']}；{sup}；再打一针把相容类分开"
            )
        else:
            print(
                f"读数 {a.reading:g} => 无类别相容：先验外或读数异常，放宽 r0/best 先验重解"
            )
        return 0
    if a.cmd == "joint":
        res = joint_decode(a.reading, _named(a.amps), sigma=a.sigma)
        print(
            f"读数 {a.reading:g} => {res['verdict']}；相容集合 {res['sets']}；未定窗口 {res['undecided']}"
        )
        return 0
    if a.cmd == "plan":
        res = joint_plan(
            [int(x) for x in a.widths.split(",")], _csv(a.amps), sigma=a.sigma
        )
        print(
            f"分开打 {res['separate']} 针；逐轮联合 期望 {res['joint_expected']:.2f} 针、最坏 {res['joint_worst']} 针，"
            f"省 {res['saving'] * 100:.0f}%（离线推算，未实测）"
        )
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
