#!/usr/bin/env python3
"""
score_and_ledger.py (v2.4) - Node-denoised experiment ledger, Headroom/proxy scorer & correlation auditor.

Key upgrades in v2.4:
- Removed bloated low-use `piggyback` subcommand
- Added `record --from-result <json>` to auto-ingest platform/probe result JSON with zero manual typing
- Automatically computes node-denoised metrics: `hv_ratio = est_hid / vis_mean` and `norm_score`
- Circuit breaker checks node-denoised gain (`hv_ratio` / `norm_score`) and enforces Stage 3.5 pivot
- `corr --normalized` audits local_proxy vs node-normalized platform score
"""

import argparse
import csv
import datetime
import json
import math
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple


def parse_float_list(s: str) -> List[float]:
    p = Path(s)
    if p.suffix.lower() == ".json" and p.exists():
        obj = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(obj, list):
            return [float(x) for x in obj]
        if isinstance(obj, dict):
            return [float(v) for v in obj.values()]
        raise ValueError(f"Unsupported JSON weights format in {p}")
    return [float(x.strip()) for x in s.split(",") if x.strip()]


def average_ranks(values: List[float]) -> List[float]:
    n = len(values)
    indexed = sorted(enumerate(values), key=lambda x: x[1])
    ranks = [0.0] * n
    i = 0
    while i < n:
        j = i
        while j + 1 < n and indexed[j + 1][1] == indexed[i][1]:
            j += 1
        avg_r = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[indexed[k][0]] = avg_r
        i = j + 1
    return ranks


def spearman_rho(xs: List[float], ys: List[float]) -> float:
    rx, ry = average_ranks(xs), average_ranks(ys)
    mx, my = sum(rx) / len(rx), sum(ry) / len(ry)
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    den_x = math.sqrt(sum((a - mx) ** 2 for a in rx))
    den_y = math.sqrt(sum((b - my) ** 2 for b in ry))
    return num / (den_x * den_y) if (den_x > 0 and den_y > 0) else 0.0


def kendall_tau_b(xs: List[float], ys: List[float]) -> float:
    n = len(xs)
    conc = disc = ties_x = ties_y = 0
    for i in range(n):
        for j in range(i + 1, n):
            dx, dy = xs[i] - xs[j], ys[i] - ys[j]
            if dx == 0 and dy == 0:
                continue
            if dx == 0:
                ties_x += 1
            elif dy == 0:
                ties_y += 1
            elif dx * dy > 0:
                conc += 1
            else:
                disc += 1
    denom = math.sqrt((conc + disc + ties_x) * (conc + disc + ties_y))
    return (conc - disc) / denom if denom > 0 else 0.0


def _project_simplex(v: List[float], s: float = 1.0) -> List[float]:
    if not v:
        return []
    u = sorted(v, reverse=True)
    cssv = theta = 0.0
    for i, val in enumerate(u):
        cssv += val
        t = (cssv - s) / (i + 1)
        if val - t > 0:
            theta = t
    return [max(0.0, x - theta) for x in v]


def _load_records(path: Path) -> List[Dict[str, object]]:
    if path.suffix.lower() == ".csv":
        with path.open("r", encoding="utf-8-sig", newline="") as f:
            return list(csv.DictReader(f))
    obj = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(obj, list):
        return obj
    if isinstance(obj, dict):
        for k in ("rows", "leaderboard", "entries", "records", "data"):
            if isinstance(obj.get(k), list):
                return obj[k]
    raise ValueError(f"Unsupported input format in {path}")


def _first_present(obj: dict, *keys: str) -> Optional[float]:
    for k in keys:
        if k in obj and obj[k] is not None:
            return obj[k]
    return None


def _extract_result_json(
    path: Path, vis_count: int = 5, total_count: int = 50
) -> Dict[str, Optional[float]]:
    """Auto-parse CANNJudge / xray_work result JSON into (platform_score, vis_mean, est_hid, rank)."""
    obj = json.loads(path.read_text(encoding="utf-8"))
    score = _first_present(obj, "score", "platform_score", "probe_score")
    rank = obj.get("rank")
    found = obj.get("found")
    if isinstance(found, list) and len(found) == 2:
        if isinstance(found[0], int) and isinstance(found[1], (int, float)):
            rank, score = found[0], float(found[1])
        elif isinstance(found[0], int) and isinstance(found[1], dict):
            rank, score = found[0], found[1].get("score")
    elif isinstance(found, dict):
        rank = found.get("rank", rank)
        score = found.get("score", score)
    elif isinstance(obj.get("ranking"), dict):
        rank = obj["ranking"].get("rank", rank)
        score = obj["ranking"].get("score", score)

    vis = _first_present(obj, "vis_mean", "vis_avg", "vis")
    if vis is None:
        # Compute vis_mean from testcase list if present
        tcs = None
        for container in (
            obj,
            obj.get("platform") or {},
            obj.get("submission") or {},
            obj.get("result") or {},
        ):
            if isinstance(container, dict):
                for key in (
                    "visible_cases",
                    "testcase_results",
                    "testcases",
                    "results",
                ):
                    if isinstance(container.get(key), list) and container[key]:
                        tcs = container[key]
                        break
            if tcs:
                break
        if tcs:
            vs = []
            for tc in tcs:
                if isinstance(tc, dict) and tc.get("time") and tc.get("best_time"):
                    t, bt = float(tc["time"]), float(tc["best_time"])
                    if t > 0:
                        vs.append(min(100.0, 100.0 * bt / t))
            if vs:
                vis = sum(vs) / len(vs)

    score_f = float(score) if score is not None else None
    vis_f = float(vis) if vis is not None else None
    est_hid = None
    if score_f is not None and vis_f is not None and total_count > vis_count:
        est_hid = (total_count * score_f - vis_count * vis_f) / (
            total_count - vis_count
        )
    return {
        "platform_score": round(score_f, 4) if score_f is not None else None,
        "vis_mean": round(vis_f, 4) if vis_f is not None else None,
        "est_hid": round(est_hid, 4) if est_hid is not None else None,
        "rank": int(rank) if rank is not None else None,
    }


def cmd_init(args: argparse.Namespace) -> int:
    vis = parse_float_list(args.baseline_vis) if args.baseline_vis else []
    data = {
        "op": args.op,
        "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "baseline": {
            "visible_us": vis,
            "visible_sum_us": round(sum(vis), 4) if vis else None,
            "vis_mean": args.baseline_vis_mean,
            "platform_score": args.baseline_platform,
        },
        "best_platform_score": args.baseline_platform,
        "best_hv_ratio": None,
        "best_norm_score": args.baseline_platform,
        "best_local_proxy": None,
        "best_tag": "baseline",
        "xray_weights": None,
        "probe_count": 0,
        "consecutive_no_gain": 0,
        "entries": [],
    }
    p = Path(args.ledger)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    print(
        f"[OK] Initialized ledger for {args.op} at {p} (baseline platform={args.baseline_platform}, vis_mean={args.baseline_vis_mean})"
    )
    return 0


def cmd_set_weights(args: argparse.Namespace) -> int:
    p = Path(args.ledger)
    if not p.exists():
        print(f"[ERROR] Ledger not found: {p}. Run `init` first.", file=sys.stderr)
        return 1
    ws = parse_float_list(args.weights)
    if not ws or any(w < 0 for w in ws) or sum(ws) <= 0:
        print(
            "[ERROR] --weights must contain non-negative numbers with positive sum",
            file=sys.stderr,
        )
        return 1
    data = json.loads(p.read_text(encoding="utf-8"))
    data["xray_weights"] = ws
    p.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tot = sum(ws)
    print(
        f"[OK] Saved weights ({len(ws)} buckets: {[f'{w / tot * 100:.1f}%' for w in ws]}) into {p}"
    )
    return 0


def cmd_score(args: argparse.Namespace) -> int:
    cur = parse_float_list(args.current)
    best = parse_float_list(args.best)
    if len(cur) != len(best) or not cur:
        print(
            "[ERROR] --current and --best must have the same non-zero length",
            file=sys.stderr,
        )
        return 1

    weights = None
    if args.weights:
        weights = parse_float_list(args.weights)
    elif args.ledger and Path(args.ledger).exists():
        ldata = json.loads(Path(args.ledger).read_text(encoding="utf-8"))
        xw = ldata.get("xray_weights")
        if isinstance(xw, list) and len(xw) == len(cur):
            weights = [float(x) for x in xw]
        elif isinstance(xw, dict) and len(xw) == len(cur):
            weights = [float(v) for v in xw.values()]
    if weights is None:
        weights = [1.0] * len(cur)
    if len(weights) != len(cur):
        print(
            f"[ERROR] weights length ({len(weights)}) must match --current ({len(cur)})",
            file=sys.stderr,
        )
        return 1

    prev = parse_float_list(args.prev) if args.prev else None
    if prev is not None and len(prev) != len(cur):
        print("[ERROR] --prev length must match --current", file=sys.stderr)
        return 1

    total_w = sum(weights)
    weighted_sum = prev_weighted_sum = 0.0
    cliffs: List[Tuple[int, float]] = []
    dom_cliffs: List[Tuple[int, float, float]] = []
    saturated: List[int] = []
    headrooms: List[Tuple[int, float]] = []

    hdr_prev = " | Cur/Prev" if prev is not None else ""
    print(
        f"{'Case':<6} | {'W%':>5} | {'Cur(us)':>8} | {'Best(us)':>8} | {'Cur/Best':>8}{hdr_prev} | {'Score':>6} | {'Hdrm':>5} | {'Status'}"
    )
    print("-" * (92 if prev is not None else 81))
    for i, (c, b, w) in enumerate(zip(cur, best, weights)):
        w_frac = w / total_w if total_w > 0 else 0.0
        ratio_best = c / b if b > 0 else float("inf")
        sc = min(100.0, 100.0 * b / c) if c > 0 else 0.0
        hdrm = w_frac * (100.0 - sc)
        weighted_sum += sc * w_frac
        headrooms.append((i, hdrm))

        flags = []
        prev_col = ""
        if prev is not None:
            psc = min(100.0, 100.0 * b / prev[i]) if prev[i] > 0 else 0.0
            prev_weighted_sum += psc * w_frac
            ratio_prev = c / prev[i] if prev[i] > 0 else float("inf")
            prev_col = f" | {ratio_prev:>7.3f}x"
            if (
                w_frac >= args.dominant_weight
                and ratio_prev > 1.0 + args.dominant_cliff_pct / 100.0
            ):
                flags.append(f"DOMINANT_CLIFF(+{(ratio_prev - 1.0) * 100:.1f}%)")
                dom_cliffs.append((i, w_frac * 100.0, ratio_prev))
            elif ratio_prev > 1.0 + args.cliff_pct / 100.0:
                flags.append(f"CLIFF(+{(ratio_prev - 1.0) * 100:.1f}%)")
                cliffs.append((i, ratio_prev))
        elif ratio_best > 1.0 + args.cliff_pct / 100.0:
            flags.append(f"CLIFF_VS_BEST(+{(ratio_best - 1.0) * 100:.1f}%)")
            cliffs.append((i, ratio_best))

        if ratio_best <= 1.0:
            flags.append("SATURATED")
            saturated.append(i)
        print(
            f"#{i:<5} | {w_frac * 100:>4.1f}% | {c:>8.3f} | {b:>8.3f} | {ratio_best:>7.3f}x{prev_col} | {sc:>6.2f} | {hdrm:>5.2f} | {', '.join(flags) or 'OK'}"
        )

    print("-" * (92 if prev is not None else 81))
    print(
        f"Weighted Proxy Score : {weighted_sum:.2f} / 100.00 | Sum(cur)={sum(cur):.3f} us vs Sum(best)={sum(best):.3f} us"
    )
    headrooms.sort(key=lambda x: x[1], reverse=True)
    if headrooms and headrooms[0][1] > 0:
        print(
            f"Top Headroom Bucket  : Case #{headrooms[0][0]} (+{headrooms[0][1]:.2f} pts max remaining gain)"
        )
    if saturated:
        print(
            f"[INFO] {len(saturated)}/{len(cur)} case(s) at 100-pt cap ({saturated}); further speedup yields 0 online pts."
        )

    if prev is not None:
        delta_pts = weighted_sum - prev_weighted_sum
        print(
            f"Delta vs Prev Proxy  : {delta_pts:+.2f} pts ({prev_weighted_sum:.2f} -> {weighted_sum:.2f})"
        )
        if 0.0 <= delta_pts < args.min_gain_pts:
            print(
                f"[WARN][BELOW_NOISE_FLOOR] +{delta_pts:.2f} pts < +{args.min_gain_pts:.2f} pts threshold; likely masked by node jitter."
            )

    if dom_cliffs:
        for idx, wp, rp in dom_cliffs:
            print(
                f"[VETO][DOMINANT_CLIFF] Case #{idx} (weight={wp:.1f}%) regressed +{(rp - 1.0) * 100:.2f}% vs --prev. REJECTED!"
            )
        return 2
    if cliffs:
        print(
            f"[WARN] REGRESSION CLIFF on {len(cliffs)} case(s) (>+{args.cliff_pct:.1f}% slower): {[c[0] for c in cliffs]}"
        )
        return 2
    return 0


def cmd_forensics(args: argparse.Namespace) -> int:
    rows = _load_records(Path(args.input))
    N, k = args.total_count, args.vis_count
    H = N - k
    if H <= 0:
        print("[ERROR] total-count must exceed vis-count", file=sys.stderr)
        return 1

    pts: List[Tuple[str, float, float, float]] = []
    for idx, r in enumerate(rows):
        label = str(r.get("rank") or r.get("name") or r.get("id") or f"#{idx + 1}")
        tot_raw = r.get("total") if r.get("total") is not None else r.get("score")
        vis_raw = r.get("vis") if r.get("vis") is not None else r.get("vis_avg")
        hid_raw = r.get("est_hid") if r.get("est_hid") is not None else r.get("hid")
        if vis_raw is None or (tot_raw is None and hid_raw is None):
            continue
        vis = float(vis_raw)
        if hid_raw is not None and str(hid_raw).strip() != "":
            hid = float(hid_raw)
            tot = float(tot_raw) if tot_raw is not None else (k * vis + H * hid) / N
        else:
            tot = float(tot_raw)
            hid = (N * tot - k * vis) / H
        pts.append((label, tot, vis, hid))

    if len(pts) < 3:
        print(
            f"[ERROR] Need >= 3 leaderboard rows with (vis, total/est_hid); got {len(pts)}",
            file=sys.stderr,
        )
        return 1

    pts.sort(key=lambda x: x[1], reverse=True)
    xs, ys = [p[2] for p in pts], [p[3] for p in pts]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    beta = sxy / sxx if sxx > 1e-12 else 0.0
    alpha = my - beta * mx
    r_val = sxy / math.sqrt(sxx * syy) if (sxx > 1e-12 and syy > 1e-12) else 0.0
    r2 = r_val * r_val

    best_cliff = (0.0, None, None)
    for i in range(len(pts)):
        for j in range(i + 1, len(pts)):
            if abs(pts[i][2] - pts[j][2]) <= args.match_tol:
                gap = abs(pts[i][3] - pts[j][3])
                if gap > best_cliff[0]:
                    best_cliff = (gap, pts[i], pts[j])

    top1 = pts[0]
    top1_hv = f"{top1[3] / top1[2]:.4f}" if top1[2] > 0 else "N/A"
    print(f"=== Leaderboard Forensics (0-Probe, n={len(pts)}, vis={k}/{N}) ===")
    print(
        f"Top-1        : {top1[0]} | total={top1[1]:.2f} | vis={top1[2]:.2f} | est_hid={top1[3]:.2f} | h/v={top1_hv}"
    )
    print(
        f"OLS vis->hid : est_hid = {beta:+.3f} * vis + {alpha:+.2f} | r={r_val:+.3f} | R^2={r2:.3f}"
    )
    if best_cliff[1] is not None:
        gap, pa, pb = best_cliff
        print(
            f"Matched-Vis  : Max hidden cliff = {gap:.2f} pts at |d_vis| <= {args.match_tol:.1f} ({pa[0]}: {pa[3]:.2f} vs {pb[0]}: {pb[3]:.2f})"
        )

    if args.my_vis is not None and args.my_total is not None:
        my_hid = (N * args.my_total - k * args.my_vis) / H
        tot_gap = top1[1] - args.my_total
        vis_coupled_hid = max(0.0, beta * (top1[2] - args.my_vis))
        vis_coupled_tot = (
            k * max(0.0, top1[2] - args.my_vis) + H * vis_coupled_hid
        ) / N
        resid_hid = max(0.0, (top1[3] - my_hid) - vis_coupled_hid)
        my_hv = f"{my_hid / args.my_vis:.4f}" if args.my_vis > 0 else "N/A"
        print(
            f"Gap vs Top-1 : {tot_gap:+.2f} pts (mine: tot={args.my_total:.2f}, vis={args.my_vis:.2f}, hid={my_hid:.2f}, h/v={my_hv})"
        )
        print(
            f"Decomp Est.  : ~{vis_coupled_tot:.2f} pts Visible-coupled | ~{resid_hid * H / N:.2f} pts Hidden-only cliff(s)"
        )

    verdict = (
        "VISIBLE_DOMINATED -> attack visible-like hot path first (check Cold#0 Scalar!)."
        if (beta >= 0.45 and r2 >= 0.55 and best_cliff[0] < 5.0)
        else (
            "DUAL_TRACK -> isolate visible-coupled micro track AND hidden cliff track."
            if (best_cliff[0] >= 5.0 and beta >= 0.30)
            else "HIDDEN_DIVERGENT -> run msprof_xray.py --grid vs Built-in to hunt hidden cliffs."
        )
    )
    print(f"Verdict      : {verdict}")
    return 0


def cmd_fit_weights(args: argparse.Namespace) -> int:
    bucket_names: List[str] = []
    X: List[List[float]] = []
    y: List[float] = []
    tags: List[str] = []

    if args.observations:
        obj = json.loads(Path(args.observations).read_text(encoding="utf-8"))
        bucket_names = list(obj.get("buckets", []))
        for r in obj.get("submits", obj.get("observations", [])):
            if r.get("bucket_scores") is None or r.get("target") is None:
                continue
            tags.append(str(r.get("tag", f"s{len(tags)}")))
            X.append([float(v) for v in r["bucket_scores"]])
            y.append(float(r["target"]))
    elif args.ledger:
        ldata = json.loads(Path(args.ledger).read_text(encoding="utf-8"))
        bucket_names = list(ldata.get("bucket_names") or [])
        for e in ldata.get("entries", []):
            bs = e.get("bucket_scores")
            ps = (
                e.get("est_hid")
                if args.use_est_hid
                else (
                    e["norm_score"]
                    if e.get("norm_score") is not None
                    else e.get("platform_score")
                )
            )
            if bs is not None and ps is not None:
                tags.append(str(e["tag"]))
                X.append([float(v) for v in bs])
                y.append(float(ps))
    else:
        print("[ERROR] Provide --observations or --ledger", file=sys.stderr)
        return 1

    if len(X) < 2:
        print(
            f"[ERROR] Need >= 2 submissions with bucket_scores & target (got {len(X)})",
            file=sys.stderr,
        )
        return 1
    m = len(X[0])
    if not bucket_names or len(bucket_names) != m:
        bucket_names = [f"B{i}" for i in range(m)]

    prior = parse_float_list(args.prior) if args.prior else [1.0 / m] * m
    s_pr = sum(prior) or 1.0
    prior = [p / s_pr for p in prior]

    if args.diff:
        A, b = [], []
        for i in range(len(X)):
            for j in range(i + 1, len(X)):
                A.append([X[j][k] - X[i][k] for k in range(m)])
                b.append(y[j] - y[i])
    else:
        A, b = X, y

    w = list(prior)
    max_norm2 = max((sum(r[k] * r[k] for k in range(m)) for r in A), default=1.0)
    lam = args.ridge * max(1.0, max_norm2)
    lr = 1.0 / (max(1.0, len(A) * max_norm2 / 4.0) + lam)
    for _ in range(4000):
        grad = [0.0] * m
        for row, yi in zip(A, b):
            err = sum(row[k] * w[k] for k in range(m)) - yi
            for k in range(m):
                grad[k] += 2.0 * err * row[k]
        for k in range(m):
            grad[k] = grad[k] / len(A) + 2.0 * lam * (w[k] - prior[k])
        w = _project_simplex([w[k] - lr * grad[k] for k in range(m)], 1.0)

    raw_preds = [sum(row[k] * w[k] for k in range(m)) for row in X]
    offset = sum(yi - pi for yi, pi in zip(y, raw_preds)) / len(y) if args.diff else 0.0
    preds = [pi + offset for pi in raw_preds]
    rmse = math.sqrt(sum((pi - yi) ** 2 for pi, yi in zip(preds, y)) / len(y))
    ranges = [max(row[j] for row in X) - min(row[j] for row in X) for j in range(m)]

    print(
        f"=== 0-Probe Simplex NNLS Weight Inversion (n={len(X)}, mode={'diff' if args.diff else 'direct'}) ==="
    )
    for name, wj, rng in zip(bucket_names, w, ranges):
        print(
            f"  {name:<16} | {wj * 100:>6.1f}% | span={rng:>6.2f} | {'UNEXCITED' if rng < 1.0 else 'IDENTIFIED'}"
        )
    print(f"Fit RMSE : {rmse:.2f} pts (offset={offset:+.2f})")

    if args.save and args.ledger and Path(args.ledger).exists():
        lp = Path(args.ledger)
        ldata = json.loads(lp.read_text(encoding="utf-8"))
        ldata["xray_weights"] = [round(x, 4) for x in w]
        ldata["bucket_names"] = bucket_names
        lp.write_text(json.dumps(ldata, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"[OK] Saved inverted weights to {lp}")

    if rmse > args.max_rmse:
        print(
            f"[ALERT][UNEXPLAINED_RESIDUAL] RMSE={rmse:.2f} > {args.max_rmse:.2f} pts."
        )
        return 2
    return 0


def cmd_record(args: argparse.Namespace) -> int:
    p = Path(args.ledger)
    if not p.exists():
        print(f"[ERROR] Ledger not found: {p}. Run `init` first.", file=sys.stderr)
        return 1
    data = json.loads(p.read_text(encoding="utf-8"))

    plat = args.platform_score
    vis_mean = args.vis_mean
    est_hid = args.est_hid
    rank = args.rank

    if args.from_result:
        parsed = _extract_result_json(
            Path(args.from_result),
            vis_count=args.vis_count,
            total_count=args.total_count,
        )
        if plat is None:
            plat = parsed["platform_score"]
        if vis_mean is None:
            vis_mean = parsed["vis_mean"]
        if est_hid is None:
            est_hid = parsed["est_hid"]
        if rank is None:
            rank = parsed["rank"]

    if (
        est_hid is None
        and plat is not None
        and vis_mean is not None
        and args.total_count > args.vis_count
    ):
        est_hid = round(
            (args.total_count * plat - args.vis_count * vis_mean)
            / (args.total_count - args.vis_count),
            4,
        )

    hv_ratio = (
        round(est_hid / vis_mean, 4)
        if (est_hid is not None and vis_mean and vis_mean > 0)
        else None
    )

    # Compute node-normalized score anchored to baseline vis_mean (or first observed vis_mean)
    ref_vis = (data.get("baseline") or {}).get("vis_mean")
    if ref_vis is None and vis_mean is not None:
        data.setdefault("baseline", {})["vis_mean"] = vis_mean
        ref_vis = vis_mean
    norm_score = None
    if hv_ratio is not None and ref_vis is not None:
        norm_hid = hv_ratio * float(ref_vis)
        norm_score = round(
            (
                args.vis_count * float(ref_vis)
                + (args.total_count - args.vis_count) * norm_hid
            )
            / args.total_count,
            2,
        )

    entry = {
        "ts": datetime.datetime.now().isoformat(timespec="seconds"),
        "tag": args.tag,
        "kind": "probe" if args.is_probe else "eval",
        "hypothesis": args.hypothesis,
        "decision": args.decision,
        "local_us": args.local_us,
        "local_proxy": args.local_proxy,
        "platform_score": plat,
        "rank": rank,
        "vis_mean": vis_mean,
        "est_hid": est_hid,
        "hv_ratio": hv_ratio,
        "norm_score": norm_score,
        "bucket_scores": parse_float_list(args.bucket_scores)
        if args.bucket_scores
        else None,
        "note": args.note or "",
    }
    data["entries"].append(entry)

    if args.is_probe:
        data["probe_count"] = int(data.get("probe_count", 0)) + 1
        p.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        print(
            f"[OK] Recorded PROBE #{data['probe_count']} {args.tag} | score={plat} vis={vis_mean} hid={est_hid}"
        )
        print(
            "[INFO] Remember to sync distilled facts via Hub MCP wf_record_probe_result for team-wide dedup & reuse (no hard probe cap)."
        )
        return 0

    # Track real denoised improvement (prevents false keep on lucky fast node or false revert on slow node)
    prev_best_hv = data.get("best_hv_ratio")
    prev_best_plat = data.get("best_platform_score")
    improved = False
    if args.decision == "keep":
        if hv_ratio is not None:
            if prev_best_hv is None or hv_ratio >= prev_best_hv + 0.005:
                improved = True
                data["best_hv_ratio"] = hv_ratio
                data["best_norm_score"] = norm_score
                data["best_tag"] = args.tag
        elif plat is not None:
            if prev_best_plat is None or plat > prev_best_plat + 0.5:
                improved = True
                data["best_tag"] = args.tag
        else:
            improved = True  # local-only keep

        if plat is not None and (prev_best_plat is None or plat > prev_best_plat):
            data["best_platform_score"] = plat
        if args.local_proxy is not None:
            blp = data.get("best_local_proxy")
            if blp is None or args.local_proxy > blp:
                data["best_local_proxy"] = args.local_proxy

        data["consecutive_no_gain"] = (
            0 if improved else int(data.get("consecutive_no_gain", 0)) + 1
        )
    elif args.decision == "revert":
        data["consecutive_no_gain"] = int(data.get("consecutive_no_gain", 0)) + 1

    p.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    print(
        f"[OK] Recorded {args.tag} ({args.decision}) | plat={plat} (rk=#{rank}) | vis={vis_mean} | "
        f"hid={est_hid} | h/v={hv_ratio} | norm={norm_score} | no_gain={data['consecutive_no_gain']}/2"
    )

    if data["consecutive_no_gain"] >= 2:
        print(
            "\n!!! CIRCUIT BREAKER TRIGGERED (exit 2) !!!\n"
            f"Consecutive no-denoised-gain rounds = {data['consecutive_no_gain']} (>= 2).\n"
            "STOP threshold/routing micro-tuning immediately!\n"
            "Pivot to Stage 3.5: Empty-Kernel peel, Cold#0 Scalar audit, Single-.o DataTypeForBinQuery, PACK64, or 4-group PMU."
        )
        return 2
    return 0


def cmd_corr(args: argparse.Namespace) -> int:
    p = Path(args.ledger)
    if not p.exists():
        print(f"[ERROR] Ledger not found: {p}", file=sys.stderr)
        return 1
    data = json.loads(p.read_text(encoding="utf-8"))
    target_key = "norm_score" if args.normalized else "platform_score"
    pairs = []
    for e in data.get("entries", []):
        if e.get("kind") == "probe":
            continue
        lp = e.get("local_proxy")
        yv = (
            e.get(target_key)
            if e.get(target_key) is not None
            else e.get("platform_score")
        )
        if lp is not None and yv is not None:
            pairs.append((e["tag"], float(lp), float(yv)))

    if len(pairs) < 3:
        print(
            f"[INFO] Need >= 3 paired (local_proxy, {target_key}) entries (currently {len(pairs)})."
        )
        return 0

    xs, ys = [x for _, x, _ in pairs], [y for _, _, y in pairs]
    rho, tau = spearman_rho(xs, ys), kendall_tau_b(xs, ys)
    print(f"=== Local Proxy vs Online {target_key} Correlation (n={len(pairs)}) ===")
    for tag, x, y in pairs[-8:]:
        print(f"  {tag:<14} | local_proxy={x:6.2f} | {target_key}={y:6.2f}")
    print(f"Spearman rho : {rho:+.3f} | Kendall tau : {tau:+.3f}")
    if tau < 0.40 or rho < 0.50:
        print(
            "[ALERT][MISALIGNED_PROXY] Local proxy is NOT positively aligned with online scores!\n"
            "Check: (1) Cold#0 micro-kernel timing vs warm median, (2) L2 mode (mid32m vs cold256m), (3) Headroom weights."
        )
        return 2
    print("[OK] Local proxy shows positive rank alignment with online scores.")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    p = Path(args.ledger)
    if not p.exists():
        print(f"[ERROR] Ledger not found: {p}", file=sys.stderr)
        return 1
    data = json.loads(p.read_text(encoding="utf-8"))
    entries = data.get("entries", [])
    evals = [e for e in entries if e.get("kind") != "probe"]
    keeps = sum(1 for e in evals if e["decision"] == "keep")
    reverts = sum(1 for e in evals if e["decision"] == "revert")
    print(
        f"Op: {data['op']} | Best: {data.get('best_tag')} "
        f"(plat={data.get('best_platform_score')}, h/v={data.get('best_hv_ratio')}, norm={data.get('best_norm_score')}) | "
        f"Evals: {len(evals)} (keep={keeps}, rev={reverts}) | Probes: {data.get('probe_count', 0)} (unlimited, team-dedup)"
    )
    print(
        f"No-Gain Streak: {data.get('consecutive_no_gain', 0)}/2 {'[CIRCUIT BREAKER -> STAGE 3.5]' if data.get('consecutive_no_gain', 0) >= 2 else '[OK]'}"
    )
    for e in evals[-5:]:
        print(
            f"  - {e['tag']} [{e['decision']}] plat={e.get('platform_score')} vis={e.get('vis_mean')} h/v={e.get('hv_ratio')} norm={e.get('norm_score')} | {e['hypothesis'][:60]}"
        )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Ascend C contest denoised ledger, scorer & correlation auditor (v2.5)"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init")
    p_init.add_argument("--ledger", required=True)
    p_init.add_argument("--op", required=True)
    p_init.add_argument("--baseline-vis", default="")
    p_init.add_argument(
        "--baseline-vis-mean",
        type=float,
        default=None,
        help="Baseline visible avg score (0-100) for node normalization",
    )
    p_init.add_argument("--baseline-platform", type=float, default=None)
    p_init.set_defaults(func=cmd_init)

    p_sw = sub.add_parser("set-weights")
    p_sw.add_argument("--ledger", required=True)
    p_sw.add_argument("--weights", required=True)
    p_sw.set_defaults(func=cmd_set_weights)

    p_for = sub.add_parser("forensics")
    p_for.add_argument("--input", required=True)
    p_for.add_argument("--vis-count", type=int, default=5)
    p_for.add_argument("--total-count", type=int, default=50)
    p_for.add_argument("--match-tol", type=float, default=2.0)
    p_for.add_argument("--my-vis", type=float, default=None)
    p_for.add_argument("--my-total", type=float, default=None)
    p_for.set_defaults(func=cmd_forensics)

    p_fw = sub.add_parser("fit-weights")
    p_fw.add_argument("--observations", default=None)
    p_fw.add_argument("--ledger", default=None)
    p_fw.add_argument("--use-est-hid", action="store_true")
    p_fw.add_argument("--diff", action="store_true")
    p_fw.add_argument("--ridge", type=float, default=0.05)
    p_fw.add_argument("--prior", default=None)
    p_fw.add_argument("--max-rmse", type=float, default=3.5)
    p_fw.add_argument("--save", action="store_true")
    p_fw.set_defaults(func=cmd_fit_weights)

    p_sc = sub.add_parser("score")
    p_sc.add_argument("--ledger", default=None)
    p_sc.add_argument("--current", required=True)
    p_sc.add_argument("--best", required=True)
    p_sc.add_argument("--prev", default=None)
    p_sc.add_argument("--weights", default=None)
    p_sc.add_argument("--cliff-pct", type=float, default=5.0)
    p_sc.add_argument("--dominant-weight", type=float, default=0.35)
    p_sc.add_argument("--dominant-cliff-pct", type=float, default=1.5)
    p_sc.add_argument("--min-gain-pts", type=float, default=1.5)
    p_sc.set_defaults(func=cmd_score)

    p_rec = sub.add_parser("record")
    p_rec.add_argument("--ledger", required=True)
    p_rec.add_argument("--tag", required=True)
    p_rec.add_argument("--hypothesis", required=True)
    p_rec.add_argument(
        "--decision", choices=["keep", "revert", "pending"], required=True
    )
    p_rec.add_argument(
        "--from-result",
        default=None,
        help="Auto-parse platform/probe result JSON (populates score, rank, vis_mean, est_hid, h/v, norm_score)",
    )
    p_rec.add_argument(
        "--is-probe",
        action="store_true",
        help="Mark as X-Ray delay probe (excluded from circuit breaker; sync to Hub via wf_record_probe_result)",
    )
    p_rec.add_argument("--local-us", type=float, default=None)
    p_rec.add_argument("--local-proxy", type=float, default=None)
    p_rec.add_argument(
        "--platform_score",
        "--platform-score",
        dest="platform_score",
        type=float,
        default=None,
    )
    p_rec.add_argument("--vis-mean", type=float, default=None)
    p_rec.add_argument("--est-hid", type=float, default=None)
    p_rec.add_argument("--rank", type=int, default=None)
    p_rec.add_argument("--vis-count", type=int, default=5)
    p_rec.add_argument("--total-count", type=int, default=50)
    p_rec.add_argument("--bucket-scores", default=None)
    p_rec.add_argument("--note", default="")
    p_rec.set_defaults(func=cmd_record)

    p_corr = sub.add_parser("corr")
    p_corr.add_argument("--ledger", required=True)
    p_corr.add_argument(
        "--normalized",
        action="store_true",
        help="Correlate local_proxy against node-normalized score instead of raw platform_score",
    )
    p_corr.set_defaults(func=cmd_corr)

    p_st = sub.add_parser("status")
    p_st.add_argument("--ledger", required=True)
    p_st.set_defaults(func=cmd_status)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
