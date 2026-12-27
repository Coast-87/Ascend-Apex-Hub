"""Explicit rule snapshots, local scenarios and paired backtests."""

import math
from bisect import bisect_left
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from statistics import mean

_MIN_CALIBRATION_PAIRS = 3
SEGMENT = (
    "scope",
    "architecture",
    "era",
    "model",
    "model_version",
    "window",
    "panel_hash",
    "score_band",
    "weights_ref",
    "rule_id",
)


def stamp(s):
    t = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if not t.tzinfo:
        raise ValueError("时间必须带时区")
    return t.timestamp()


def num(x, positive=False):
    if type(x) not in (int, float):
        raise ValueError("缺少有效数值")
    x = float(x)
    if not math.isfinite(x) or (positive and x <= 0):
        raise ValueError("数值超出范围")
    return x


def score_point(time, best, rule):
    time, best = num(time, True), num(best, True)
    cap = num(rule["cap"], True)
    if rule["formula"] == "log":
        base = num(rule["base"], True)
        if base <= 1:
            raise ValueError("对数底必须大于 1")
        return cap / (1 + max(0, math.log(time) - math.log(best)) / math.log(base))
    if rule["formula"] == "inverse":
        return cap if time <= best else cap * (best / time)
    raise ValueError("未知公式，不能自动套用历史公式")


def unavailable(*reasons):
    return dict(status="不可计算", missing=list(reasons))


def score_snapshot(s):
    r = s.get("rule", {})
    required = [
        "scope",
        "submission_id",
        "snapshot_id",
        "tbest_snapshot_id",
        "observed_at",
        "points",
    ]
    missing = [k for k in required if not s.get(k)]
    missing += [
        "rule." + k
        for k in (
            "rule_id",
            "formula",
            "cap",
            "factor",
            "bonus",
            "total_cases",
            "public_ids",
            "source",
            "status",
        )
        if r.get(k) is None
    ]
    if missing:
        return unavailable(*missing)
    if r["status"] not in ("historical", "verified"):
        return unavailable("规则待复核")
    t = stamp(s["observed_at"])
    if (r.get("from") and t < stamp(r["from"])) or (
        r.get("until") and t >= stamp(r["until"])
    ):
        return unavailable("规则不在有效期内")
    if r.get("scope", s["scope"]) != s["scope"]:
        return unavailable("题目不匹配")
    ids = {p["id"] for p in s["points"]}
    n = r["total_cases"]
    if (
        not ids
        or len(ids) != len(s["points"])
        or ids != set(r["public_ids"])
        or len(ids) != len(r["public_ids"])
        or type(n) is not int
        or n <= 0
        or len(ids) > n
    ):
        return unavailable("公开点缺失、重复或总数不符")
    factor, bonus = num(r["factor"], True), num(r["bonus"])
    weights = r.get("weights", {})
    if type(r.get("equal_weight")) is not bool:
        return unavailable("equal_weight")
    if not r.get("equal_weight") and (len(weights) != n or not ids <= weights.keys()):
        return unavailable("完整权重")
    w = (
        {i: 1 for i in ids}
        if r.get("equal_weight")
        else {i: num(v, True) for i, v in weights.items()}
    )
    den = n if r.get("equal_weight") else math.fsum(w.values())
    public_w = math.fsum(w[i] for i in ids)
    per = {}
    for p in s["points"]:
        i = p["id"]
        try:
            value = score_point(p["latency_us"], p["tbest_us"], r)
        except (ValueError, KeyError, TypeError) as ex:
            return unavailable(f"{i} 时间或公式无效 {ex}")
        if "point_decimals" in r:
            if (
                type(r["point_decimals"]) is not int
                or not 0 <= r["point_decimals"] <= 12
            ):
                return unavailable("point_decimals")
            value = float(
                Decimal(str(value)).quantize(
                    Decimal(1).scaleb(-r["point_decimals"]), ROUND_HALF_UP
                )
            )
        per[i] = dict(
            score=value,
            latency_us=p["latency_us"],
            tbest_us=p["tbest_us"],
            contribution=value * w[i] / den * factor,
            capped=p["latency_us"] <= p["tbest_us"],
            weight=w[i],
        )
    vis = math.fsum(p["contribution"] for p in per.values())
    result = dict(
        status="历史复算" if r["status"] == "historical" else "复算",
        rule_id=r["rule_id"],
        snapshot_id=s["snapshot_id"],
        scope=s["scope"],
        submission_id=s["submission_id"],
        tbest_snapshot_id=s["tbest_snapshot_id"],
        points=per,
        public_contribution=vis,
        public_mean=vis * den / public_w / factor,
        denominator=den,
        hidden_mean=None,
        hidden_remainder=None,
        group_contribution=None,
        decimals=r.get("decimals"),
    )
    if type(r.get("decimals", 2)) is not int or not 0 <= r.get("decimals", 2) <= 12:
        return unavailable("decimals")
    if len(ids) == n:
        result["recomputed_total"] = vis + bonus
        if s.get("actual_score") is not None:
            result["difference"] = vis + bonus - num(s["actual_score"])
    elif s.get("actual_score") is not None:
        h = num(s["actual_score"]) - bonus - vis
        result.update(
            hidden_remainder=h, hidden_mean=h * den / (den - public_w) / factor
        )
        tol = 0.5 * 10 ** (-r.get("decimals", 2))
        if h < -tol or h > factor * r["cap"] * (den - public_w) / den + tol:
            return unavailable("余差超出规则允许范围，复核快照")
    return result


public_hidden_split = score_snapshot


def group_contribution(groups):
    # weights are fractions of the entire task, never proxy counts
    used, total, value = set(), 0, 0
    for g in groups:
        if not g.get("members") or not g.get("basis") or g.get("hit") is not True:
            return unavailable("组别命中、成员或权重依据未证实")
        if used.intersection(g["members"]) or len(set(g["members"])) != len(
            g["members"]
        ):
            return unavailable("分组重叠，须先拆为互斥集合")
        used.update(g["members"])
        weight = num(g["weight"], True)
        total += weight
        value += num(g["mean_delta"]) * weight
    if total > 1 + 1e-10:
        return unavailable("权重超过全题")
    return dict(
        identified_delta=value,
        unknown_weight=max(0, 1 - total),
        delta_estimate=value if math.isclose(total, 1) else None,
    )


def score_sensitivity(score, share, reductions, rule, target=None):
    cap, s, w = num(rule["cap"], True), num(score, True), num(share, True)
    if w > 1 or s > cap or rule["formula"] != "log" or rule["base"] <= 1:
        raise ValueError("仅适用于历史对数式、合法权重与分数")
    log_base = math.log(num(rule["base"], True))
    out = dict(
        assumptions="所选组各点同分，参照固定，其他点不变。基础分口径",
        max_gain=(cap - s) * w,
        scenarios=[],
    )
    for x in reductions:
        x = num(x)
        if not 0 <= x < 1:
            raise ValueError("降幅应在 [0,1)")
        v = cap / (1 + max(0, cap / s - 1 + math.log1p(-x) / log_base))
        out["scenarios"].append(dict(reduction=x, point_score=v, gain=w * (v - s)))
    if target is not None:
        t = num(target, True)
        out["required_reduction"] = (
            (0 if t <= s else -math.expm1(log_base * (cap / t - cap / s)))
            if t <= cap
            else None
        )
    return out


def compare_versions(a, b):
    if not a.get("scope") or a["scope"] != b.get("scope"):
        return dict(status="不可比", reasons=["题目身份"])
    if ("points" in a) != ("points" in b):
        return dict(status="不可比", reasons=["不能用本地代理直接配对平台点"])
    if "points" in a:
        if not a.get("testset_id") or a["testset_id"] != b.get("testset_id"):
            return dict(status="不可比", reasons=["testset_id"])
        x, y = score_snapshot(a), score_snapshot(b)
        if (
            "points" not in x
            or "points" not in y
            or x["points"].keys() != y["points"].keys()
        ):
            return dict(status="不可比", reasons=["快照或逐点身份"])
        ap = {p["id"]: p for p in a["points"]}
        bp = {p["id"]: p for p in b["points"]}
        ref = [dict(p, tbest_us=bp[p["id"]]["tbest_us"]) for p in a["points"]]
        z = score_snapshot(dict(b, points=ref, actual_score=None))
        if "points" not in z:
            return dict(status="不可比", reasons=["参照重算失败"])
        rows = {}
        for i in ap:
            v = y["points"][i]["contribution"]
            rows[i] = dict(
                time_delta_us=bp[i]["latency_us"] - ap[i]["latency_us"],
                own_delta=v - x["points"][i]["contribution"],
                common_delta=v - z["points"][i]["contribution"],
            )
        return dict(
            status="仅历史参考"
            if not a.get("submission_type")
            or a.get("submission_type") != b.get("submission_type")
            else "条件可比",
            drift=b.get("drift", "UNKNOWN"),
            versions_bound=all(
                row.get(field)
                for row in (a, b)
                for field in ("version_hash", "kernel_hash", "host_hash")
            ),
            original_total_delta=num(b["actual_score"]) - num(a["actual_score"])
            if a.get("actual_score") is not None and b.get("actual_score") is not None
            else None,
            reference=b["snapshot_id"],
            scope="仅匹配公开点",
            points=rows,
            own_delta=y["public_contribution"] - x["public_contribution"],
            common_delta=y["public_contribution"] - z["public_contribution"],
        )
    fields = (
        "device",
        "architecture",
        "launch_count",
        "toolchain",
        "runner_hash",
        "panel_hash",
        "batch_id",
        "direction",
        "window",
        "statistic",
        "weights_ref",
    )
    diff = [k for k in fields if not a.get(k) or a[k] != b.get(k)]
    holes = [
        k
        for k in ("version_hash", "kernel_hash", "host_hash")
        if not a.get(k) or not b.get(k)
    ]
    return dict(
        status="不可比" if diff else ("仅历史参考" if holes else "直接可比"),
        reasons=diff + holes,
        drift=b.get("drift", "UNKNOWN"),
    )


def _is_diagnostic_row(row) -> bool:
    if not isinstance(row, dict):
        return False
    return bool(
        row.get("exclude_from_scoring_calibration")
        or row.get("submission_type") == "diagnostic"
        or row.get("account_purpose") == "main_diagnostic"
    )


def feedback(pred, actual, baseline, comparison_status="直接可比"):
    if _is_diagnostic_row(pred):
        return unavailable("诊断回执禁止进入普通计分反馈与校准")
    if (
        comparison_status not in ("直接可比", "条件可比")
        or actual is None
        or baseline is None
    ):
        return unavailable("无可比实分")
    a, b = num(actual), num(baseline)
    d = float(Decimal(str(a)) - Decimal(str(b)))
    p = pred.get("delta_estimate")
    if p is None:
        return unavailable("无预计增分")
    p = num(p)
    e = (
        num(pred["score_estimate"]) - a
        if pred.get("score_estimate") is not None
        else None
    )
    interval = pred.get("interval")
    return dict(
        actual_delta=d,
        delta_error=p - d,
        abs_delta_error=abs(p - d),
        score_error=e,
        abs_score_error=abs(e) if e is not None else None,
        direction_match=(p * d > 0 or p == d == 0),
        recovery_pct=100 * p / d if d else None,
        ratio_warning=abs(d) < 0.01,
        interval_hit=interval[0] <= a <= interval[1] if interval else None,
        comparison_status=comparison_status,
    )


def forecast(p):
    required = (
        "scope",
        "prediction_id",
        "baseline_hash",
        "candidate_hash",
        "panel_hash",
        "window",
        "model",
        "created_at",
        "data_cutoff",
        "baseline_score_ref",
        "snapshot_id",
        "weights_ref",
        "anchor_id",
        "kind",
    )
    missing = [k for k in required if not p.get(k)]
    if missing or p.get("baseline_score") is None:
        return unavailable(
            *(missing + (["baseline_score"] if p.get("baseline_score") is None else []))
        )
    if stamp(p["data_cutoff"]) > stamp(p["created_at"]):
        return unavailable("截止时间晚于预测")
    if p["kind"] not in ("scenario", "replay", "prospective"):
        return unavailable("预测类型")
    base = num(p["baseline_score"])
    out = {k: p[k] for k in required}
    out.update(
        model_version=p.get("model_version", "1"),
        level="E1",
        interval=p.get("interval"),
        assumptions=p.get("assumptions", []),
        baseline_score=base,
    )
    if out["interval"] is not None:
        low, high = out["interval"]
        if num(low) > num(high):
            return unavailable("interval")
    if p.get("calibration_required") and not p.get("calibration_ref"):
        return unavailable("calibration_ref")
    if p["model"] == "M0":
        delta = 0
    else:
        if (
            not p.get("experiment_ids")
            or not p.get("available_at")
            or stamp(p["available_at"]) > stamp(p["data_cutoff"])
        ):
            return unavailable("实验缺失或晚于截止时间")
        if p["model"] == "M3":
            g = group_contribution(p["groups"])
            if g.get("delta_estimate") is None:
                return dict(out, **g, warning="未识别部分不补零")
            delta = g["delta_estimate"]
        elif p["model"] in ("M1", "M2"):
            rows = p["cases"]
            if not rows or len({x["id"] for x in rows}) != len(rows):
                return unavailable("样本为空或重复")
            if not math.isclose(math.fsum(num(x["weight"], True) for x in rows), 1):
                return unavailable("权重和须为 1")
            rule = p["rule"]
            if not rule.get("rule_id") or rule.get("scope", p["scope"]) != p["scope"]:
                return unavailable("规则身份")
            vals = []
            for x in rows:
                t, b, c, tbest = [
                    num(x[k], True)
                    for k in ("reference_us", "baseline_us", "candidate_us", "tbest_us")
                ]
                migrated = t * c / b if p["model"] == "M1" else t + c - b
                if migrated <= 0:
                    return unavailable("绝对差外推非正")
                vals.append(
                    (score_point(migrated, tbest, rule) - score_point(t, tbest, rule))
                    * x["weight"]
                )
            delta = math.fsum(vals) * num(rule["factor"], True)
            out["rule_id"] = rule["rule_id"]
        else:
            return unavailable("未知模型")
    if p.get("calibration_required"):
        fit = p.get("calibration")
        if (
            not fit
            or fit.get("scope") != p["scope"]
            or not fit.get("pairs")
            or "slope" not in fit
        ):
            return unavailable("缺可复核的校准结果")
        if stamp(fit["data_cutoff"]) > stamp(p["data_cutoff"]) or any(
            p["candidate_hash"] in pair for pair in fit["pairs"]
        ):
            return unavailable("校准包含目标或未来信息")
        if any(fit.get(k) != p.get(k) for k in SEGMENT):
            return unavailable("校准适用范围不符")
        out.update(raw_delta=delta, calibration_ref=p["calibration_ref"])
        delta *= num(fit["slope"])
    out.update(delta_estimate=delta, score_estimate=base + delta)
    return out


def _training_values(row):
    return num(row.get("raw_delta", row["delta_estimate"])), num(row["actual_delta"])


def calibrate(rows, target):
    """Fit a zero-intercept transfer on independent prior version pairs only."""
    seen = {}
    for x in rows:
        if _is_diagnostic_row(x):
            continue
        if x["baseline_hash"] == x["candidate_hash"]:
            continue
        if any(x[k] != target[k] for k in SEGMENT):
            continue
        key = (x["baseline_hash"], x["candidate_hash"])
        if target["candidate_hash"] in key or stamp(x["available_at"]) >= stamp(
            target["data_cutoff"]
        ):
            continue
        if key in seen or key[::-1] in seen:
            raise ValueError("同一训练版本对重复，请先按既定口径聚合")
        seen[key] = _training_values(x)
    den = sum(x * x for x, y in seen.values())
    if not den or len(seen) < _MIN_CALIBRATION_PAIRS:
        return unavailable("有效历史版本对不足或无变化")
    return dict(
        slope=sum(x * y for x, y in seen.values()) / den,
        n=len(seen),
        pairs=list(seen),
        level="E2",
        interval=None,
        **{k: target[k] for k in SEGMENT + ("data_cutoff",)},
    )


def _rolling_fits(rows):
    """Fit a single segment of unique pairs, without re-parsing every prefix."""
    targets = sorted((stamp(r["data_cutoff"]), i) for i, r in enumerate(rows))
    try:
        available = [stamp(r["available_at"]) for r in rows]
        pending = [
            (available[i], i, *_training_values(r))
            for i, r in enumerate(rows)
            if r["baseline_hash"] != r["candidate_hash"]
        ]
        pending.sort(reverse=True)
    except (KeyError, TypeError, AttributeError, ValueError, OverflowError):
        # Some fields might never be consulted. Preserve calibrate's lazy
        # validation and the order in which it reports invalid inputs.
        pending = None

    order, xx, xy = [], [], []
    versions = set()
    for cutoff, i in targets:
        t = rows[i]
        at = stamp(t["available_at"]) if pending is None else available[i]
        if at <= cutoff:
            raise ValueError("目标实分在回测截止前已知")
        while pending and pending[-1][0] < cutoff:
            _, j, x, y = pending.pop()
            # The time window grows monotonically, but sum must see the
            # products in input order, including for late receipts.
            pos = bisect_left(order, j)
            order.insert(pos, j)
            xx.insert(pos, x * x)
            xy.insert(pos, x * y)
            versions.update((rows[j]["baseline_hash"], rows[j]["candidate_hash"]))
        if pending is None or t["candidate_hash"] in versions:
            # Reused targets require pair-specific exclusions.
            yield t, calibrate(rows, t)
        elif len(xx) >= _MIN_CALIBRATION_PAIRS and (den := sum(xx)):
            yield t, {"slope": sum(xy) / den, "n": len(xx)}


def backtest(rows):
    results = []
    rows = [r for r in rows if not _is_diagnostic_row(r)]
    if rows and any(any(r[k] != rows[0][k] for k in SEGMENT) for r in rows):
        return unavailable("请按算子、架构、时期、面板、窗口与模型分组回测")
    if len({frozenset((r["baseline_hash"], r["candidate_hash"])) for r in rows}) != len(
        rows
    ):
        return unavailable("存在重复版本对，须先按既定口径聚合")
    for t, fit in _rolling_fits(rows):
        if "slope" not in fit:
            continue
        actual = num(t["actual_delta"])
        p = fit["slope"] * num(t.get("raw_delta", t["delta_estimate"]))
        results.append(
            dict(
                target=t["candidate_hash"],
                n=fit["n"],
                actual=actual,
                predicted=p,
                error=p - actual,
                m0_error=-actual,
                direction_match=(p * actual > 0 or actual == p == 0),
            )
        )
    if not results:
        return unavailable("无可回测的独立版本对")
    return dict(
        rows=results,
        level="E2",
        evaluated_pairs=len(results),
        independent_versions=len(
            {r[k] for r in rows for k in ("candidate_hash", "baseline_hash")}
        ),
        shared_baselines=len(rows) - len({r["baseline_hash"] for r in rows}),
        mae=mean(abs(r["error"]) for r in results),
        m0_mae=mean(abs(r["m0_error"]) for r in results),
        direction_accuracy=mean(r["direction_match"] for r in results),
    )


def explain_error(error, bounds):
    for k, v in bounds.items():
        if k not in [f"E{i:02d}" for i in range(1, 10)] or num(v) < 0:
            raise ValueError("需提供 E01–E09 的非负绝对上界")
    return dict(
        error=error,
        bounds=bounds,
        E10_min_unexplained=max(0, abs(num(error)) - sum(bounds.values())),
        limitation="已给界限之和仅用于保守核对，不作因果分摊",
    )


def validate_frozen(rows, policy):
    """Evaluate frozen predictions once per independent pair against predeclared criteria."""
    if not rows or any(r["kind"] != "prospective" for r in rows):
        return unavailable("prospective predictions only")
    if any(_is_diagnostic_row(r) for r in rows):
        return unavailable("诊断回执禁止参与冻结预测验证")
    if any(any(r[k] != rows[0][k] for k in SEGMENT) for r in rows):
        return unavailable("mixed evaluation cohorts")
    pairs = {frozenset((r["baseline_hash"], r["candidate_hash"])) for r in rows}
    if len(pairs) != len(rows) or any(len(p) != 2 for p in pairs):
        return unavailable("repeated or identical versions")
    expected = policy.get("predictions", {})
    if len(expected) != len(rows) or any(
        expected.get(r["prediction_id"]) != [r["baseline_hash"], r["candidate_hash"]]
        for r in rows
    ):
        return unavailable("incomplete predeclared cohort")
    if any(
        policy.get("segment", {}).get(k) != rows[0][k] for k in SEGMENT if k != "scope"
    ):
        return unavailable("unexpected evaluation segment")
    n = len(rows)
    thresholds = policy["criteria"]
    size = thresholds["minimum_pairs"]
    accuracy = num(thresholds["min_direction_accuracy"], True)
    coverage = num(thresholds["min_interval_coverage"], True)
    if type(size) is not int or size < 2 or max(accuracy, coverage) > 1:
        raise ValueError("invalid validation thresholds")
    result = dict(
        level="E2",
        evaluated_pairs=n,
        score_mae=mean(r["abs_score_error"] for r in rows),
        delta_mae=mean(r["abs_delta_error"] for r in rows),
        m0_mae=mean(abs(r["actual_delta"]) for r in rows),
        direction_accuracy=mean(r["direction_match"] for r in rows),
        interval_coverage=None,
        independent_versions=len(set().union(*pairs)),
        independent_submissions=len(
            {
                r[k]
                for r in rows
                for k in ("baseline_submission_id", "candidate_submission_id")
            }
        ),
        shared_baselines=n - len({r["baseline_hash"] for r in rows}),
    )
    if all(r["interval_hit"] is not None for r in rows):
        result["interval_coverage"] = mean(r["interval_hit"] for r in rows)
    if (
        n >= size
        and result["direction_accuracy"] >= accuracy
        and result["delta_mae"] < result["m0_mae"]
    ):
        result["level"] = "E3"
        if (
            result["score_mae"] <= num(thresholds["max_score_mae"])
            and result["delta_mae"] <= num(thresholds["max_delta_mae"])
            and result["interval_coverage"] is not None
            and result["interval_coverage"] >= coverage
        ):
            result["level"] = "E4"
    return result
