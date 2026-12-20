#!/usr/bin/env python3
"""
msprof_xray.py (v2.4) - CANN 9.1.0 / 910B msprof op_summary CSV X-Ray analyzer.

Key upgrades in v2.4:
- Fixes CANN 9.1.0 Block Num column detection (previously missed "Block Num")
- Dual-horizon reporting: Run#0 Cold AND Warm Median side-by-side (never hides micro-kernel cold cliffs)
- Extracts absolute pipe times (aiv_scalar_time, aiv_mte2_time, aiv_mte3_time, aiv_vec_time, total_cycles)
- Detects <10 us cold scalar bottleneck vs Built-in and directs to Stage 3.5 (Empty-Kernel / PACK64 / Single-.o)
- Supports optional bucket weights in --grid mode to rank by Headroom = Weight * (1 - Score/100)
"""

import argparse
import csv
import glob
import json
import math
import os
import re
import statistics
import sys
from typing import Dict, List, Optional, Tuple

COL_CANDIDATES = {
    "op_name": ["Op Name", "OP Name", "op_name", "Name"],
    "op_type": ["Op Type", "OP Type", "op_type", "Type"],
    "duration_us": [
        "Task Duration(us)",
        "Task Duration",
        "Duration(us)",
        "task_duration_us",
    ],
    "block_dim": ["Block Num", "Block Dim", "block_num", "block_dim"],
    "aiv_time_us": ["aiv_time(us)", "aicore_time(us)"],
    "total_cycles": ["aiv_total_cycles", "aic_total_cycles", "total_cycles"],
    "vec_ratio": ["aiv_vec_ratio", "vec_ratio", "aic_vec_ratio", "Vector Ratio"],
    "mte2_ratio": ["aiv_mte2_ratio", "mte2_ratio", "aic_mte2_ratio", "MTE2 Ratio"],
    "mte3_ratio": ["aiv_mte3_ratio", "mte3_ratio", "aic_mte3_ratio", "MTE3 Ratio"],
    "scalar_ratio": [
        "aiv_scalar_ratio",
        "scalar_ratio",
        "aic_scalar_ratio",
        "Scalar Ratio",
    ],
    "vec_time_us": ["aiv_vec_time(us)", "vec_time(us)"],
    "mte2_time_us": ["aiv_mte2_time(us)", "mte2_time(us)", "aic_mte2_time(us)"],
    "mte3_time_us": ["aiv_mte3_time(us)", "mte3_time(us)"],
    "scalar_time_us": ["aiv_scalar_time(us)", "scalar_time(us)", "aic_scalar_time(us)"],
    "icache_miss": [
        "aiv_icache_miss_rate",
        "icache_miss_rate",
        "icache_miss",
        "aic_icache_miss_rate",
    ],
}


def resolve_csv_path(path: str) -> str:
    if os.path.isfile(path):
        return path
    if os.path.isdir(path):
        matches = glob.glob(
            os.path.join(path, "**", "op_summary_*.csv"), recursive=True
        )
        if not matches:
            matches = glob.glob(os.path.join(path, "**", "*.csv"), recursive=True)
        if not matches:
            raise FileNotFoundError(
                f"No op_summary_*.csv found under directory: {path}"
            )
        matches.sort(key=os.path.getmtime, reverse=True)
        return matches[0]
    raise FileNotFoundError(f"Path not found: {path}")


def find_col(headers: List[str], candidates: List[str]) -> Optional[str]:
    header_map = {h.strip(): h for h in headers}
    lower_map = {h.strip().lower(): h for h in headers}
    for cand in candidates:
        if cand in header_map:
            return header_map[cand]
        if cand.lower() in lower_map:
            return lower_map[cand.lower()]
    return None


def parse_float(val: Optional[str]) -> Optional[float]:
    if val is None:
        return None
    s = str(val).strip().replace("%", "")
    if not s or s.upper() in ("N/A", "NA", "NONE", "-"):
        return None
    try:
        v = float(s)
        return v if math.isfinite(v) else None
    except ValueError:
        return None


def percentile(sorted_vals: List[float], p: float) -> float:
    if not sorted_vals:
        return float("nan")
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    k = (len(sorted_vals) - 1) * p
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return sorted_vals[int(k)]
    return sorted_vals[f] * (c - k) + sorted_vals[c] * (k - f)


def summarize_vals(vals: List[float]) -> Dict[str, float]:
    if not vals:
        return {
            "n": 0,
            "median": float("nan"),
            "iqr": float("nan"),
            "p20": float("nan"),
            "min": float("nan"),
        }
    s = sorted(vals)
    return {
        "n": len(s),
        "median": statistics.median(s),
        "iqr": percentile(s, 0.75) - percentile(s, 0.25),
        "p20": percentile(s, 0.20),
        "min": s[0],
    }


def med_or_nan(rows: List[Dict[str, Optional[float]]], key: str) -> float:
    vals = [r[key] for r in rows if r.get(key) is not None]
    return statistics.median(vals) if vals else float("nan")


def classify_bottleneck(
    median_us: float,
    cold_us: float,
    vec: float,
    mte2: float,
    mte3: float,
    scalar: float,
    icache: float = float("nan"),
    cold_icache: float = float("nan"),
) -> Tuple[str, str]:
    vals = [v for v in (vec, mte2, mte3, scalar) if not math.isnan(v)]
    if not vals:
        return (
            "Unknown (missing pipe ratios)",
            "Re-run msprof with --aic-metrics=PipeUtilization",
        )

    v = 0.0 if math.isnan(vec) else vec
    m2 = 0.0 if math.isnan(mte2) else mte2
    m3 = 0.0 if math.isnan(mte3) else mte3
    sc = 0.0 if math.isnan(scalar) else scalar
    ic = 0.0 if math.isnan(icache) else icache
    cic = 0.0 if math.isnan(cold_icache) else cold_icache

    if (ic >= 0.05 or cic >= 0.12) and min(median_us, cold_us) < 15.0:
        return (
            f"Cold / I-Cache Miss-Bound (Warm L1I={ic * 100:.1f}%, Cold#0={cic * 100:.1f}%)",
            "Run Stage 3.5: Empty-Kernel peel, single-.o DataTypeForBinQuery, shrink hot ELF (<1KB), keep ICachePreLoad<=4",
        )
    if max(v, m2, m3, sc) < 0.25 and median_us < 10.0:
        return (
            "Launch / Floor-Bound (Micro Kernel)",
            "Check Empty-Kernel floor vs Built-in, Zero-TPipe, 2-3 load PACK64, reduce blockDim",
        )
    if (m2 + m3) >= 0.55 or max(m2, m3) >= 0.45:
        dom = "MTE2 (GM->UB read)" if m2 >= m3 else "MTE3 (UB->GM write)"
        return (
            f"Memory-Bound ({dom})",
            "512B L2-aligned tiling, 32B-block DataCopy fastpath, 2D DataCopyPad/Gather UB assembly, EVENT_ID0/1 Ping-Pong",
        )
    if v >= 0.55:
        return (
            "Vector Compute-Bound",
            "Algorithmic/math reduction (avoid Exp/Ln), widen vector chunk length, remove redundant V-ops",
        )
    if sc >= 0.30:
        return (
            "Scalar / GM-Load Contention-Bound",
            "Zero-TPipe + raw pointer bypass, PACK64 (2-3 uint64 loads for multi-core), Brcb/Gather over scalar loops",
        )
    return (
        "Mixed / Pipeline-Stall",
        "Inspect L2Cache/MemoryUB/Memory PMUs (4-group audit) or SKIP_* ablation to isolate true stall",
    )


def load_op_summary(
    csv_path: str, op_filter: Optional[str], drop_warmup: int
) -> Dict[str, object]:
    with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            raise ValueError(f"Empty CSV header in {csv_path}")
        cols = {
            k: find_col(reader.fieldnames, cands) for k, cands in COL_CANDIDATES.items()
        }
        if not cols["duration_us"]:
            raise ValueError(
                f"Cannot find Task Duration column in {csv_path}. Headers: {reader.fieldnames}"
            )

        pat = re.compile(op_filter, re.IGNORECASE) if op_filter else None
        matched_rows = []
        for row in reader:
            name = (row.get(cols["op_name"], "") if cols["op_name"] else "").strip()
            otype = (row.get(cols["op_type"], "") if cols["op_type"] else "").strip()
            if pat and not (pat.search(name) or pat.search(otype)):
                continue
            dur = parse_float(row.get(cols["duration_us"]))
            if dur is None:
                continue
            item: Dict[str, object] = {
                "op_name": name or otype or "unknown",
                "op_type": otype or name or "unknown",
                "duration_us": dur,
            }
            for k in (
                "block_dim",
                "aiv_time_us",
                "total_cycles",
                "vec_ratio",
                "mte2_ratio",
                "mte3_ratio",
                "scalar_ratio",
                "vec_time_us",
                "mte2_time_us",
                "mte3_time_us",
                "scalar_time_us",
                "icache_miss",
            ):
                item[k] = parse_float(row.get(cols[k])) if cols[k] else None
            matched_rows.append(item)

    if not matched_rows:
        raise ValueError(f"No rows matched filter={op_filter!r} in {csv_path}")

    r0 = matched_rows[0]
    effective = (
        matched_rows[drop_warmup:] if len(matched_rows) > drop_warmup else matched_rows
    )
    dropped = len(matched_rows) - len(effective)

    dur_stats = summarize_vals([r["duration_us"] for r in effective])
    vec_med = med_or_nan(effective, "vec_ratio")
    mte2_med = med_or_nan(effective, "mte2_ratio")
    mte3_med = med_or_nan(effective, "mte3_ratio")
    sc_med = med_or_nan(effective, "scalar_ratio")
    ic_med = med_or_nan(effective, "icache_miss")
    cold_ic0 = r0["icache_miss"] if r0["icache_miss"] is not None else float("nan")
    bdims = [int(r["block_dim"]) for r in effective if r.get("block_dim") is not None]
    bdim_mode = (
        statistics.mode(bdims)
        if bdims
        else (int(r0["block_dim"]) if r0.get("block_dim") is not None else None)
    )

    label, advice = classify_bottleneck(
        dur_stats["median"],
        r0["duration_us"],
        vec_med,
        mte2_med,
        mte3_med,
        sc_med,
        ic_med,
        cold_ic0,
    )

    return {
        "csv_path": csv_path,
        "op_name": r0["op_name"],
        "total_rows": len(matched_rows),
        "dropped_warmup": dropped,
        "used_rows": len(effective),
        "block_dim": bdim_mode,
        "cold_run0_us": r0["duration_us"],
        "cold_icache0": cold_ic0,
        "cold_scalar_us": r0["scalar_time_us"]
        if r0.get("scalar_time_us") is not None
        else float("nan"),
        "cold_mte2_us": r0["mte2_time_us"]
        if r0.get("mte2_time_us") is not None
        else float("nan"),
        "cold_mte3_us": r0["mte3_time_us"]
        if r0.get("mte3_time_us") is not None
        else float("nan"),
        "cold_cycles": r0["total_cycles"]
        if r0.get("total_cycles") is not None
        else float("nan"),
        "dur": dur_stats,
        "aiv_time_us": med_or_nan(effective, "aiv_time_us"),
        "cycles": med_or_nan(effective, "total_cycles"),
        "vec": vec_med,
        "mte2": mte2_med,
        "mte3": mte3_med,
        "scalar": sc_med,
        "icache": ic_med,
        "vec_us": med_or_nan(effective, "vec_time_us"),
        "mte2_us": med_or_nan(effective, "mte2_time_us"),
        "mte3_us": med_or_nan(effective, "mte3_time_us"),
        "scalar_us": med_or_nan(effective, "scalar_time_us"),
        "bottleneck": label,
        "advice": advice,
    }


def fmt_ratio(v: float) -> str:
    return "N/A" if math.isnan(v) else f"{v * 100:.1f}%"


def fmt_us(v: float) -> str:
    return "N/A" if math.isnan(v) else f"{v:.3f} us"


def print_single(title: str, data: Dict[str, object]) -> None:
    d = data["dur"]
    print(f"=== {title} ===")
    print(f"File       : {data['csv_path']}")
    print(
        f"Op/Samples : {data['op_name']} | {data['used_rows']} warm used (dropped {data['dropped_warmup']} of {data['total_rows']}) | BlockNum: {data['block_dim']}"
    )
    print(
        f"Cold #0    : Dur={data['cold_run0_us']:.3f} us | Scalar={fmt_us(data['cold_scalar_us'])} | "
        f"MTE2={fmt_us(data['cold_mte2_us'])} | MTE3={fmt_us(data['cold_mte3_us'])} | L1I={fmt_ratio(data['cold_icache0'])}"
    )
    print(
        f"Warm Stats : Median={d['median']:.3f} us | P20={d['p20']:.3f} us | Min={d['min']:.3f} us | IQR={d['iqr']:.3f} us"
    )
    print(
        f"Warm Pipes : Vec={fmt_ratio(data['vec'])} ({fmt_us(data['vec_us'])}) | "
        f"MTE2={fmt_ratio(data['mte2'])} ({fmt_us(data['mte2_us'])}) | "
        f"MTE3={fmt_ratio(data['mte3'])} ({fmt_us(data['mte3_us'])}) | "
        f"Scalar={fmt_ratio(data['scalar'])} ({fmt_us(data['scalar_us'])}) | L1I={fmt_ratio(data['icache'])}"
    )
    print(f"Bottleneck : {data['bottleneck']}")
    print(f"Next Move  : {data['advice']}")


def print_comparison(custom: Dict[str, object], builtin: Dict[str, object]) -> None:
    cd, bd = custom["dur"], builtin["dur"]
    warm_sp = bd["median"] / cd["median"] if cd["median"] > 0 else float("nan")
    cold_sp = (
        builtin["cold_run0_us"] / custom["cold_run0_us"]
        if custom["cold_run0_us"] > 0
        else float("nan")
    )
    print("\n=== Custom vs Built-in Side-by-Side (Cold#0 + Warm) ===")
    print(f"{'Metric':<20} | {'Custom':>12} | {'Built-in':>12} | {'Delta / Ratio':>16}")
    print("-" * 69)
    print(
        f"{'Block Num':<20} | {str(custom['block_dim']):>12} | {str(builtin['block_dim']):>12} | {'':>16}"
    )
    print(
        f"{'Run#0 Cold (us)':<20} | {custom['cold_run0_us']:>12.3f} | {builtin['cold_run0_us']:>12.3f} | {cold_sp:>14.2f}x"
    )
    print(
        f"{'Warm Median (us)':<20} | {cd['median']:>12.3f} | {bd['median']:>12.3f} | {warm_sp:>14.2f}x"
    )
    print(
        f"{'Warm P20 (us)':<20} | {cd['p20']:>12.3f} | {bd['p20']:>12.3f} | {(bd['p20'] / cd['p20'] if cd['p20'] > 0 else 0):>14.2f}x"
    )
    for key, label in [
        ("cold_scalar_us", "Cold#0 Scalar (us)"),
        ("scalar_us", "Warm Scalar (us)"),
        ("mte2_us", "Warm MTE2 (us)"),
        ("mte3_us", "Warm MTE3 (us)"),
        ("vec_us", "Warm Vec (us)"),
    ]:
        cv, bv = custom[key], builtin[key]
        delta = "N/A" if (math.isnan(cv) or math.isnan(bv)) else f"{cv - bv:>+13.3f} us"
        print(f"{label:<20} | {fmt_us(cv):>12} | {fmt_us(bv):>12} | {delta:>16}")
    for key, label in [
        ("cold_icache0", "Cold#0 L1I Miss"),
        ("icache", "Warm L1I Miss"),
    ]:
        cv, bv = custom[key], builtin[key]
        diff = (
            "N/A"
            if (math.isnan(cv) or math.isnan(bv))
            else f"{(cv - bv) * 100:>+13.1f} pp"
        )
        print(f"{label:<20} | {fmt_ratio(cv):>12} | {fmt_ratio(bv):>12} | {diff:>16}")

    # Cold micro-kernel diagnostic alert (catches hidden framework/scalar overhead masked by warm median)
    cs0, bs0 = custom["cold_scalar_us"], builtin["cold_scalar_us"]
    if (
        custom["cold_run0_us"] < 12.0
        and not math.isnan(cs0)
        and not math.isnan(bs0)
        and (cs0 - bs0) >= 0.25
    ):
        print(
            f"\n[ALERT][COLD_SCALAR_GAP] Cold#0 Scalar is +{cs0 - bs0:.3f} us slower than Built-in "
            f"({cs0:.3f} vs {bs0:.3f} us) even if warm median looks close! "
            f"Run Stage 3.5: Empty-Kernel peel + single-.o DataTypeForBinQuery + PACK64."
        )


def run_grid_scan(
    grid_path: str, top_k: int = 10, weights_path: Optional[str] = None
) -> int:
    """Batch Custom-vs-TBE cliff scanner; supports optional bucket weights for Headroom ranking."""
    bucket_weights: Dict[str, float] = {}
    if weights_path:
        if os.path.exists(weights_path):
            obj = json.loads(open(weights_path, "r", encoding="utf-8").read())
            if isinstance(obj, dict):
                raw_w = obj.get("xray_weights", obj)
                if isinstance(raw_w, dict):
                    bucket_weights = {str(k): float(v) for k, v in raw_w.items()}
        else:
            for item in weights_path.split(","):
                if "=" in item:
                    k, v = item.split("=", 1)
                    bucket_weights[k.strip()] = float(v.strip())

    rows: List[Dict[str, object]] = []
    if grid_path.lower().endswith(".json"):
        obj = json.loads(open(grid_path, "r", encoding="utf-8").read())
        raw_rows = (
            obj if isinstance(obj, list) else obj.get("cases", obj.get("rows", []))
        )
    else:
        with open(grid_path, "r", encoding="utf-8-sig", newline="") as f:
            raw_rows = list(csv.DictReader(f))

    bucket_counts: Dict[str, int] = {}
    for r in raw_rows:
        b = str(r.get("bucket") or r.get("mode") or "-")
        bucket_counts[b] = bucket_counts.get(b, 0) + 1

    total_bw = sum(bucket_weights.values()) if bucket_weights else 0.0
    for idx, r in enumerate(raw_rows):
        name = str(r.get("case") or r.get("name") or r.get("shape") or f"case_{idx}")
        bucket = str(r.get("bucket") or r.get("mode") or "-")
        cus = parse_float(
            r.get("custom_us") if r.get("custom_us") is not None else r.get("custom")
        )
        tbe = parse_float(
            r.get("tbe_us")
            if r.get("tbe_us") is not None
            else r.get("builtin_us", r.get("ref_us"))
        )
        l1i = parse_float(r.get("icache_miss", r.get("l1i_miss")))
        if cus is None or tbe is None or cus <= 0 or tbe <= 0:
            continue
        ratio = tbe / cus
        est_sc = min(100.0, 100.0 * ratio)
        loss = 100.0 - est_sc
        if bucket_weights and total_bw > 0:
            bw = bucket_weights.get(bucket, 0.0) / total_bw
            headroom = (bw / max(1, bucket_counts.get(bucket, 1))) * loss
        else:
            headroom = loss / max(1, len(raw_rows))
        rows.append(
            {
                "name": name,
                "bucket": bucket,
                "custom_us": cus,
                "tbe_us": tbe,
                "ratio": ratio,
                "est_score": est_sc,
                "loss_pts": loss,
                "headroom": headroom,
                "l1i": l1i if l1i is not None else float("nan"),
            }
        )

    if not rows:
        print(
            f"[ERROR] No valid (custom_us, tbe_us) rows found in {grid_path}",
            file=sys.stderr,
        )
        return 1

    rows.sort(
        key=lambda x: (-x["headroom"], x["ratio"]) if bucket_weights else (x["ratio"],)
    )
    cliffs = [r for r in rows if r["ratio"] < 0.90]
    saturated = [r for r in rows if r["ratio"] >= 1.00]
    avg_sc = sum(r["est_score"] for r in rows) / len(rows)

    rank_mode = "Headroom-Weighted" if bucket_weights else "TBE/Custom Asc"
    print(
        f"=== Custom vs TBE Grid Cliff Scan ({len(rows)} shapes | {rank_mode} | Avg={avg_sc:.2f} | Cliffs<0.9x={len(cliffs)} | Sat={len(saturated)}) ==="
    )
    print(
        f"{'Rank':<5} | {'Case':<22} | {'Bucket':<14} | {'Custom':>8} | {'TBE':>8} | {'TBE/Cus':>7} | {'Pts':>5} | {'Hdrm':>5} | {'Tag'}"
    )
    print("-" * 105)
    for i, r in enumerate(rows[:top_k], 1):
        tag = (
            "DEEP_CLIFF"
            if r["ratio"] < 0.70
            else (
                "CLIFF"
                if r["ratio"] < 0.90
                else ("SATURATED" if r["ratio"] >= 1.0 else "NEAR_PARITY")
            )
        )
        print(
            f"#{i:<4} | {r['name'][:22]:<22} | {r['bucket'][:14]:<14} | {r['custom_us']:>8.2f} | {r['tbe_us']:>8.2f} | "
            f"{r['ratio']:>6.2f}x | {r['est_score']:>5.1f} | {r['headroom']:>5.2f} | {tag}"
        )
    print("-" * 105)
    if cliffs:
        top = rows[0]
        print(
            f"[PRIORITY] Attack first: {top['name']} [{top['bucket']}] ({top['ratio']:.2f}x vs TBE, est headroom={top['headroom']:.2f} pts)."
        )
    if saturated:
        print(
            f"[SKIP] {len(saturated)} shape(s) already >= TBE (100-pt capped); do NOT spend iterations optimizing them."
        )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="CANN 9.1.0 msprof op_summary X-Ray (Cold#0 + Warm) & Cliff Scanner"
    )
    parser.add_argument(
        "--custom",
        default=None,
        help="Path to custom op_summary_*.csv or prof directory",
    )
    parser.add_argument(
        "--builtin",
        default=None,
        help="Optional path to built-in/baseline op_summary_*.csv or prof directory",
    )
    parser.add_argument(
        "--grid",
        default=None,
        help="Path to batch Custom-vs-TBE CSV/JSON for Top-K cliff ranking",
    )
    parser.add_argument(
        "--weights",
        default=None,
        help="Optional bucket weights for --grid Headroom ranking (ledger.json or 'b1=0.6,b2=0.4')",
    )
    parser.add_argument(
        "--top-k",
        type=int,
        default=10,
        help="Number of worst shapes to display in --grid mode (default: 10)",
    )
    parser.add_argument(
        "--op-filter", default=None, help="Regex filter on Op Name / Op Type"
    )
    parser.add_argument(
        "--drop-warmup",
        type=int,
        default=3,
        help="Number of initial runs to drop for warm median (default: 3; Run#0 Cold is always reported)",
    )
    args = parser.parse_args()

    try:
        if args.grid:
            return run_grid_scan(args.grid, top_k=args.top_k, weights_path=args.weights)
        if not args.custom:
            print("[ERROR] Either --custom or --grid must be provided", file=sys.stderr)
            return 1
        custom_data = load_op_summary(
            resolve_csv_path(args.custom), args.op_filter, args.drop_warmup
        )
        print_single("Custom Kernel X-Ray", custom_data)
        if args.builtin:
            builtin_data = load_op_summary(
                resolve_csv_path(args.builtin), args.op_filter, args.drop_warmup
            )
            print()
            print_single("Built-in / Baseline X-Ray", builtin_data)
            print_comparison(custom_data, builtin_data)
        return 0
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
