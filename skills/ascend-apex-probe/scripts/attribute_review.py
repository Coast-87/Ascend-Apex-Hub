#!/usr/bin/env python3
"""Read-only review of local attribute records. See references/attribute_review.md."""

import argparse
import csv
import hashlib
import json
import math
import re
import sys
from collections import Counter
from fractions import Fraction
from pathlib import Path


def require(ok, message):
    if not ok:
        raise ValueError(message)


def unique(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, f"重复键 {key}")
        result[key] = value
    return result


def local_path(name):
    name = str(name)
    require(
        not name.replace("\\", "/").startswith("//") and "://" not in name,
        "只支持本地路径",
    )
    return Path(name)


def load(name, *, exact=False):
    path = local_path(name)
    with path.open(encoding="utf-8-sig", newline="") as f:
        if path.suffix.lower() == ".csv":
            reader = csv.DictReader(f, strict=True)
            fields = reader.fieldnames
            require(
                fields
                and all(x.strip() for x in fields)
                and len(fields) == len(set(fields)),
                "CSV 缺列名或列名重复",
            )
            rows = list(reader)
            require(
                all(None not in r and None not in r.values() for r in rows),
                "CSV 某行列数与表头不同",
            )
            return rows
        return json.load(
            f,
            object_pairs_hook=unique,
            parse_constant=invalid_number,
            parse_float=str if exact else float,
        )


def invalid_number(x):
    raise ValueError(f"无效数值 {x}")


def field(row, key):
    require(isinstance(row, dict), f"{key} 所在记录格式错误")
    value = row.get(key)
    require(
        isinstance(value, (str, int, float))
        and not isinstance(value, bool)
        and str(value).strip(),
        f"缺失或无效字段 {key}",
    )
    return str(value).strip()


def number(value, name):
    require(
        isinstance(value, (str, int, float)) and not isinstance(value, bool),
        f"{name} 需要数值",
    )
    v = float(value)
    require(math.isfinite(v) and v >= 0, f"{name} 必须是非负有限数")
    return v


def records(data):
    rows = data.get("records") if isinstance(data, dict) else data
    require(
        isinstance(rows, list) and rows and all(isinstance(r, dict) for r in rows),
        "需要非空记录数组或 CSV 数据行",
    )
    return rows


def target(value):
    parts = [p.strip() for p in value.split("×")]
    require(all(parts) and len(parts) == len(set(parts)), f"无效属性 {value}")
    return "×".join(sorted(parts))


def documented(value):
    return isinstance(value, str) and value.strip().upper() not in {
        "",
        "UNKNOWN",
        "NA",
        "N/A",
        "?",
        "未知",
    }


def coverage(data, args):
    """Check explicit goals only. An authorized pair does not grant other queries."""
    allowed = {target(x) for x in args.allow}
    denied = [set(target(x).split("×")) for x in args.deny]

    def prohibited(name):
        parts = set(name.split("×"))
        return any(group <= parts for group in denied)

    require(not any(map(prohibited, allowed)), "授权目标与禁止项冲突")
    kinds = {
        "direct": "A",
        "derived": "B",
        "local": "C",
        "hypothesis": "D",
        "unknown": "UNKNOWN",
    }
    rows, problems, seen, present = [], [], set(), set()
    if not allowed:
        problems.append("未列明授权目标，需确认范围")
    for r in records(data):
        attr = target(field(r, "attribute"))
        scope, grade = field(r, "scope"), field(r, "grade")
        require(grade in {"A", "B", "C", "D", "UNKNOWN"}, f"{attr} 证据等级无效")
        identity = (attr, scope, grade)
        require(identity not in seen, f"同一属性、范围和等级重复 {identity}")
        seen.add(identity)
        present.add(attr)
        state = (
            "禁止" if prohibited(attr) else ("已授权" if attr in allowed else "未授权")
        )
        errors = []
        if state != "已授权" and (grade != "UNKNOWN" or r.get("conclusion")):
            errors.append("结论超出授权")
        if grade != "UNKNOWN":
            field(r, "source")
            field(r, "conclusion")
        if grade == "A" and (
            r.get("binding") != "matched" or r.get("kind") != "direct"
        ):
            errors.append("直接观测缺少匹配证据")
        if "×" in attr and grade in {"A", "B", "C"}:
            basis = r.get("joint_basis")
            if basis not in ("same_input", "measured_intersection", "bounded") or (
                basis == "bounded" and grade != "B"
            ):
                errors.append("联合关系缺可用依据，边际分布不能拼接")
            if not documented(r.get("joint_source")):
                errors.append("缺联合证据位置")
        if grade == "B":
            field(r, "assumptions")
            field(r, "error")
        if r.get("kind") and kinds.get(r["kind"]) != grade:
            errors.append("证据类型与等级冲突")
        if r.get("binding") not in (None, "", "matched") and grade != "UNKNOWN":
            errors.append("证据冲突或未绑定")
        if grade == "UNKNOWN" and r.get("conclusion"):
            errors.append("未知项不能填写已确认结论")
        problems.extend(f"{attr} ({scope}) {e}" for e in errors)
        rows.append(
            {
                "attribute": attr,
                "authorization": state,
                "scope": scope,
                "conclusion": r.get("conclusion")
                if not errors and grade in {"A", "B", "C"}
                else None,
                "hypothesis": r.get("conclusion")
                if grade == "D" and not errors
                else None,
                "grade": "UNKNOWN" if errors else grade,
                "source": r.get("source"),
                "unknown": field(r, "unknown"),
                "decision": field(r, "decision"),
                "assumptions": r.get("assumptions"),
                "error": r.get("error"),
            }
        )
    missing = sorted(allowed - present)
    problems.extend(f"{x} 缺少记录，请标明未知或提供证据" for x in missing)
    return {
        "coverage": rows,
        "missing": missing,
        "overall_restoration": "UNKNOWN",
        "issues": problems,
    }


def step_flags(row):
    steps = [int(x) for x in field(row, "step").split(",")]
    masks = [int(x) for x in field(row, "masks").split("/")]
    require(len(masks) == 5 and min(masks) >= 0, "masks 应为五个非负掩码")
    skip = masks[2] | masks[3] | masks[4]
    active = [v for i, v in enumerate(steps) if not (skip >> i & 1)]
    require(0 not in active, "有效轴步长不能为零")
    return {
        "negative_step": str(int(any(v < 0 for v in active))),
        "nonunit_step": str(int(any(abs(v) > 1 for v in active))),
    }


def cross_tab(data, args):
    def label(row, key):
        if isinstance(row.get(key), bool):
            return "true" if row[key] else "false"
        return field(row, key)

    names = args.by
    require(
        len(names) == len(set(names)) and not set(names) & {"count", "share"},
        "统计列重复或与输出字段冲突",
    )
    if args.slice_steps:
        require(
            set(names) & {"negative_step", "nonunit_step"}, "需指定至少一个步长派生列"
        )
    filters = {}
    for condition in args.where:
        key, sep, val = condition.partition("=")
        require(
            key and sep and val and key not in filters,
            f"无效或重复筛选条件 {condition}",
        )
        filters[key] = val
    counts, ids = Counter(), set()
    margins = {name: Counter() for name in names}
    for row in records(data):
        if not all(label(row, k) == v for k, v in filters.items()):
            continue
        case = field(row, args.id)
        require(case not in ids, f"输入标识重复 {case}，先限定版本、批次和方向")
        ids.add(case)
        if args.slice_steps:
            flags = step_flags(row)
            require(not row.keys() & flags.keys(), "步长派生列与已有列冲突")
            row = {**row, **flags}
        cell = tuple(label(row, n) for n in names)
        counts[cell] += 1
        for n, v in zip(names, cell):
            margins[n][v] += 1
    total = len(ids)
    require(total, "筛选后没有样本")
    cells = [
        {**dict(zip(names, cell)), "count": n, "share": n / total}
        for cell, n in sorted(counts.items())
    ]
    product = math.prod(len(m) for m in margins.values())
    entropy = -sum((n / total) * math.log2(n / total) for n in counts.values())
    return {
        "grade": "C",
        "filters": filters,
        "total": total,
        "cells": cells,
        "marginals": margins,
        "observed_product": product,
        "max_bits_observed_domains": math.log2(product),
        "entropy_bits": entropy,
    }


def linear_system(matrix, rhs):
    """Exact elimination for small rational tables, carrying the right-hand side."""
    require(
        isinstance(matrix, list)
        and matrix
        and all(isinstance(r, list) for r in matrix)
        and isinstance(rhs, list)
        and len(matrix) == len(rhs),
        "matrix 和 rhs 行数应相等且非空",
    )
    n = len(matrix[0])
    require(n and all(len(r) == n for r in matrix), "系数矩阵缺列或各行长度不同")
    a = [[Fraction(str(x)) for x in row + [value]] for row, value in zip(matrix, rhs)]
    rank = 0
    for j in range(n):
        pivot = next((i for i in range(rank, len(a)) if a[i][j]), None)
        if pivot is None:
            continue
        a[rank], a[pivot] = a[pivot], a[rank]
        for i in range(rank + 1, len(a)):
            if a[i][j]:
                factor = a[i][j] / a[rank][j]
                a[i] = [x - factor * y for x, y in zip(a[i], a[rank])]
        rank += 1
    return n, rank, not any(row[-1] for row in a[rank:])


def constraints(data, args):
    info = {}
    if isinstance(data, list):
        rows = records(data)
        pairs = unique(
            ((field(r, "axis"), field(r, "name")), field(r, "total")) for r in rows
        )
        require(
            all(k in ("row", "column") for k, _ in pairs), "axis 只能取 row 或 column"
        )
        for k in ("version", "scope", "unit", "denominator"):
            if any(k in row for row in rows):
                require(len({field(row, k) for row in rows}) == 1, f"边际口径混用 {k}")
        data = {
            axis + "s": [v for (k, _), v in pairs.items() if k == axis]
            for axis in ("row", "column")
        }
    require(isinstance(data, dict), "需要边际或系数矩阵")
    if "matrix" in data:
        require(not {"rows", "columns"} & data.keys(), "不能混合两种约束输入")
        n, rank, ok = linear_system(data["matrix"], data.get("rhs"))
    else:
        rows, cols = data.get("rows"), data.get("columns")
        require(
            isinstance(rows, list) and rows and isinstance(cols, list) and cols,
            "需要非空 rows 和 columns",
        )
        for x in rows + cols:
            number(x, "边际")
        left, right = (sum(Fraction(str(v)) for v in vs) for vs in (rows, cols))
        n, rank, ok = len(rows) * len(cols), len(rows) + len(cols) - 1, left == right
        info = {
            "row_sum": float(left),
            "column_sum": float(right),
            "difference": float(left - right),
        }
    return {
        **info,
        "variables": n,
        "rank": rank,
        "augmented_rank": rank + int(not ok),
        "structural_dof": n - rank,
        "consistent": ok,
        "dof": n - rank if ok else None,
        "issues": [] if ok else ["等式不相容，检查原始证据、口径与误差"],
    }


def cost(data, args):
    if isinstance(data, list):
        require(len(data) == 1, "CSV 成本输入应有一行")
        data = data[0]
    require(isinstance(data, dict), "需要成本对象")
    base, initial, fixed = (
        number(data.get(k), k) for k in ("baseline", "initial", "fixed")
    )
    require(base > 0, "baseline 必须大于零")
    start = initial + fixed
    result = {
        "unit": field(data, "unit"),
        "baseline": base,
        "initial": initial,
        "fixed": fixed,
        "saving_upper": 1 - start / base,
        "basis": "unknown",
        "expected_extra": None,
        "expected": None,
        "expected_saving": None,
        "worst": None,
        "actual": None,
        "actual_saving": None,
        "deviation": None,
    }
    if "scenarios" in data:
        scenarios = data["scenarios"]
        if isinstance(scenarios, str):
            scenarios = json.loads(scenarios, object_pairs_hook=unique)
        require(
            isinstance(scenarios, list) and all(isinstance(x, dict) for x in scenarios),
            "scenarios 应为互斥情景数组",
        )
        basis = field(data, "basis")
        require(basis in ("assumed", "historical"), "basis 应为 assumed 或 historical")
        if basis == "historical":
            result["source"] = field(data, "source")
        choices = [
            (number(r.get("p"), "p"), number(r.get("extra"), "extra"))
            for r in scenarios
        ]
        require(math.fsum(p for p, _ in choices) <= 1, "情景概率之和超过 1")
        extra = math.fsum(p * k for p, k in choices)
        result.update(
            basis=basis,
            expected_extra=extra,
            expected=start + extra,
            expected_saving=1 - (start + extra) / base,
            worst=start + max((k for p, k in choices if p), default=0),
        )
    if "actual" in data:
        actual = number(data["actual"], "actual")
        result.update(actual=actual, actual_saving=1 - actual / base)
        if result["expected"] is not None:
            result["deviation"] = actual - result["expected"]
    metrics = ("correct", "ambiguous", "wrong")
    if any(k in data for k in metrics):
        ns = [number(data.get(k), k) for k in metrics]
        require(
            sum(ns) > 0 and all(x.is_integer() for x in ns),
            "分类计数应为整数且合计为正",
        )
        result["rates"] = {k: n / sum(ns) for k, n in zip(metrics, ns)}
    if "entropy" in data or "conditional_entropy" in data:
        h, hc = (number(data.get(k), k) for k in ("entropy", "conditional_entropy"))
        using = "actual" if result["actual"] is not None else "expected"
        c = result[using]
        require(h >= hc and c and c > 0, "信息增益需要相容的熵和正的实耗或预计成本")
        result.update(information_cost_basis=using, bits_per_cost=(h - hc) / c)
    return result


def archive_receipt(root, key):
    """Read a saved submission only. Ignore rankings for other submission objects."""
    require(re.fullmatch(r"[a-zA-Z0-9_.-]+", key), "无效归档键")
    raw = root / (key + "-submit") / "raw"
    proof = load(raw / "l4.json")
    wanted = unique((f["path"], f["sha256"]) for f in load(raw / "l1.json")["files"])
    archived = unique((f["path"], f["sha256"]) for f in proof["files"])
    polls = sorted(raw.glob("poll-*.json"))
    require(polls, f"{key} 缺少原始轮询")
    votes, issues, prior_times = set(), [], {}
    sid, obj = field(proof, "submission_id"), field(proof, "object_id")
    for path in polls:
        data = load(path)
        sub = data["sub"]
        require(
            (field(sub, "ID"), field(sub, "_id")) == (sid, obj),
            f"{key} 轮询与 L4 身份不符",
        )
        visible = unique(
            (field(t, "testcase_id"), number(t["time"], "time"))
            for t in sub.get("result") or []
            if t.get("time") is not None
        )
        if sub.get("status") == "Pass" and visible:
            if prior_times and prior_times != visible:
                issues.append("conflicting_times")
            prior_times = visible
        for row in data["rankingRows"]:
            if row.get("submission_id") != obj:
                continue
            link = row.get("submission", {})
            if str(link.get("ID")) != sid or link.get("_id") != obj:
                issues.append("ranking_id")
            else:
                votes.add(number(row.get("score"), "score"))
    # The last poll must contain the complete object, not just a matching ranking.
    actual = unique(
        (f["path"], hashlib.sha256(f["content"].encode("utf-8")).hexdigest())
        for f in sub["files"]
        if f["editable"]
    )
    if (
        not wanted
        or wanted != archived
        or wanted != actual
        or proof.get("all_matched") is not True
    ):
        issues.append("files_sha256")
    if any(sub.get(k) != proof.get(k) for k in ("user_id", "problem_id", "status")):
        issues.append("identity_or_status")
    if sub["status"] != "Pass":
        issues.append("status")
    require(visible, f"{key} 缺少公开结果")
    if len(votes) > 1:
        issues.append("conflicting_scores")
    return {
        "submission_id": sid,
        "object_id": obj,
        "times": list(visible.values()),
        "score": next(iter(votes)) if len(votes) == 1 else None,
        "ranking_object_id": obj if len(votes) == 1 else None,
        "source": str(polls[-1]),
    }, issues


def audit(data, args):
    tol = number(args.time_tolerance, "time tolerance")
    archive = args.archive is not None
    if archive:
        require(isinstance(data, dict) and data, "归档模式需要按记录名索引的 JSON")
        summary = {
            key: {
                "submission_id": row["sub"],
                "object_id": row["obj"],
                "score": row["score"],
                "times": row["times"],
            }
            for key, row in data.items()
        }
        reference = {}
        root = local_path(args.archive)
    else:
        require(
            not local_path(args.input).samefile(local_path(args.reference)),
            "独立原始证据不能使用汇总文件自身",
        )
        summary, reference = (
            unique((field(r, "key"), r) for r in records(block))
            for block in (data, load(args.reference))
        )
    output, problems = [], []
    seen = {}
    for key in sorted(summary.keys() | reference.keys()):
        notes = []
        row = summary.get(key)
        ref = reference.get(key)
        if archive:
            try:
                ref, notes = archive_receipt(root, key)
            except (OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
                notes.append(f"缺少或无法核对归档 {exc}")
        if not row or not ref:
            notes.append("missing_record")
        else:
            for k in ("submission_id", "object_id"):
                if field(row, k) != field(ref, k):
                    notes.append(k)
                for src, rec in (("summary", row), ("reference", ref)):
                    token = src, k, field(rec, k)
                    seen.setdefault(token, []).append(key)
            if not archive:
                digest = field(row, "sha256").lower()
                if (
                    not re.fullmatch("[0-9a-f]{64}", digest)
                    or digest != field(ref, "sha256").lower()
                ):
                    notes.append("sha256")
            if ref.get("ranking_object_id") != ref["object_id"] or ref.get("score") in (
                None,
                "",
            ):
                notes.append("score_unbound")
            elif number(row.get("score"), "score") != number(ref["score"], "score"):
                notes.append("score")
            if "times" in row or "times" in ref:
                x, y = row.get("times"), ref.get("times")
                if not (
                    isinstance(x, list)
                    and isinstance(y, list)
                    and x
                    and len(x) == len(y)
                ):
                    notes.append("times_missing")
                else:
                    gap = max(
                        abs(number(a, "time") - number(b, "time")) for a, b in zip(x, y)
                    )
                    if gap > tol:
                        notes.append("times")
        output.append(
            {
                "key": key,
                "reported_id": (row or {}).get("submission_id"),
                "raw_id": (ref or {}).get("submission_id"),
                "source": (ref or {}).get("source", args.reference),
                "problems": notes,
            }
        )
    by_key = {rec["key"]: rec for rec in output}
    for (src, k, _), keys in seen.items():
        if len(keys) > 1:
            for name in keys:
                by_key[name]["problems"].append(f"duplicate_{src}_{k}")
    for rec in output:
        rec["problems"] = sorted(set(rec["problems"]))
        rec["binding"] = "review" if rec["problems"] else "matched"
        problems.extend(f"{rec['key']} {msg}" for msg in rec["problems"])
    return {"checked": len(output), "audit": output, "issues": problems}


def compare(data, args):
    """Compare one documented pair and optional same-baseline controls, never infer a hit."""
    from statistics import median

    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    from check_score import _compute_row_metrics

    rows = records(data)
    require(len(rows) >= 2, "依次提供基线、对照，可追加同基线复测")
    issues, raw, seen, sources = [], [], set(), set()
    for i, r in enumerate(rows):
        key = field(r, "id")
        require(documented(key) and key not in seen, "缺失或重复回执不能充当独立对照")
        seen.add(key)
        source = field(r, "source")
        if documented(source):
            require(source not in sources, "相同来源回执不能通过更换行 ID 重复计数")
            sources.add(source)
        score = number(r.get("score"), "score")
        require(score <= 100, "总分越界")
        raw.append({"id": key, "score": score})
        if (
            r.get("stage") != "measured"
            or r.get("binding") != "matched"
            or r.get("status") != "Pass"
        ):
            issues.append(f"{key} 缺实际测量、通过结果或版本绑定")
        for k in (
            "op",
            "scope",
            "environment",
            "window",
            "rule",
            "rule_source",
            "snapshot",
            "version",
            "source",
        ):
            v = r.get(k)
            if not documented(v):
                issues.append(f"{key} 缺 {k}")
            elif k not in ("version", "source") and v != rows[0].get(k):
                issues.append(f"{key} 的 {k} 与基线不一致")
        if i > 1 and r.get("version") != rows[0].get("version"):
            issues.append(f"{key} 不是基线同版复测")
        if r.get("rule") not in ("log", "inverse"):
            issues.append(f"{key} 计分规则未确认")
        if (
            r.get("total_cases") != rows[0].get("total_cases")
            or type(r.get("total_cases")) is not int
        ):
            issues.append(f"{key} 总例数缺失或不一致")
        if (
            not isinstance(r.get("best"), dict)
            or not r["best"]
            or r["best"] != rows[0].get("best")
        ):
            issues.append(f"{key} 公开点或 TBest 不一致")
        if (
            not isinstance(r.get("times"), dict)
            or not isinstance(r.get("best"), dict)
            or r["times"].keys() != r["best"].keys()
        ):
            issues.append(f"{key} 公开耗时 ID 不齐")
    result = {
        "raw": raw,
        "issues": issues,
        "delta_points": None,
        "control_range": None,
        "absolute_group_points": None,
        "sample_count": None,
        "potential_gain": None,
    }
    if issues:
        return result

    # Project both sums onto the full denominator. The hidden term includes all omitted cases.
    n = rows[0]["total_cases"]
    for r, item in zip(rows, raw):
        row = {
            "score": item["score"],
            "result": [{"time": r["times"][k]} for k in r["best"]],
        }
        metrics = _compute_row_metrics(row, list(r["best"].values()), n, r["rule"])
        if metrics["issues"]:
            issues.extend(f"{item['id']} {e}" for e in metrics["issues"])
            return result
        item["public_points"] = sum(metrics["vis_s"]) / n
        item["hidden_remainder"] = item["score"] - item["public_points"]
    base, candidate = raw[:2]
    result["delta_points"] = {
        k: candidate[k] - base[k]
        for k in ("score", "public_points", "hidden_remainder")
    }
    if len(rows) > 2:
        controls = [base["score"]] + [item["score"] for item in raw[2:]]
        result["control_range"] = max(controls) - min(controls)
        result["delta_vs_control_median"] = candidate["score"] - median(controls)
    else:
        issues.append("无同版重复，噪声未知")
    if not all(
        r.get("hit") == "confirmed" and documented(r.get("hit_source"))
        for r in rows[:2]
    ):
        issues.append("命中证据不足，不能归因于目标路径")
    if result["delta_points"]["score"] == 0:
        issues.append("总分无变化，不能据此判空")
    return result


def markdown(result):
    def cell(value):
        if value is None:
            return "UNKNOWN"
        if isinstance(value, (dict, list)):
            value = json.dumps(value, ensure_ascii=False, allow_nan=False)
        if isinstance(value, float):
            value = f"{value:.8g}"
        return str(value).replace("|", r"\|").replace("\r", " ").replace("\n", " ")

    def line(values):
        return "| " + " | ".join(cell(x) for x in values) + " |"

    lines = [f"## {result['command']} · {result['status']}", ""]
    for k, v in result.items():
        if k in ("command", "status") or v == []:
            continue
        if isinstance(v, list) and isinstance(v[0], dict):
            columns = list(v[0])
            lines += ["", f"### {k}", "", line(columns), line(["---"] * len(columns))]
            lines += [line(row[name] for name in columns) for row in v]
            lines.append("")
        elif k == "issues":
            lines += ["", "### 待核对", ""] + ["- " + cell(x) for x in v]
        else:
            lines.append(f"- **{k}**  {cell(v)}")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)

    def command(func, help_text):
        sub = subs.add_parser(
            func.__name__.replace("_", "-"), help=help_text, description=help_text
        )
        sub.add_argument("input", help="本地 CSV 或 JSON 路径")
        sub.add_argument(
            "--format", choices=("json", "markdown", "md"), default="markdown"
        )
        sub.set_defaults(run=func)
        return sub

    command(compare, "比较同口径回执与同版复测，分列总分、公开贡献和隐藏余差")
    cov = command(coverage, "检查属性、显式授权和证据等级")
    cov.add_argument(
        "--allow", action="append", default=[], help="已授权属性或 A×B，逐项重复"
    )
    cov.add_argument("--deny", action="append", default=[], help="明确禁止项，可重复")
    tab = command(cross_tab, "统计已知样本，按输入标识检查重复")
    tab.add_argument("--by", nargs="+", required=True, help="已获准联合统计的列名")
    tab.add_argument("--id", default="case", help="唯一标识列，默认 case")
    tab.add_argument("--where", action="append", default=[], help="筛选列=值，可重复")
    tab.add_argument(
        "--slice-steps", action="store_true", help="从 step、masks 派生切片步长标志"
    )
    command(constraints, "检查完整边际或线性约束的秩及相容性")
    command(cost, "分别核算理论、预计、最坏和实际成本")
    check = command(audit, "对照摘要和独立原始证据")
    src = check.add_mutually_exclusive_group(required=True)
    src.add_argument("--reference", help="归一化原始证据 CSV/JSON")
    src.add_argument("--archive", help="含各记录 -submit/raw 的本地归档目录")
    check.add_argument(
        "--time-tolerance", default=0, type=float, help="逐项耗时比较容差，默认 0"
    )
    args = parser.parse_args(argv)
    try:
        body = args.run(load(args.input, exact=args.command == "constraints"), args)
        status = "review" if body.get("issues") else "ok"
        result = {"command": args.command, "status": status, **body}
        rendered = json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2)
        print(rendered if args.format == "json" else markdown(result))
        return int(status == "review")
    except (
        OSError,
        ValueError,
        ArithmeticError,
        TypeError,
        KeyError,
        csv.Error,
        AttributeError,
    ) as exc:
        print(
            json.dumps(
                {"command": args.command, "status": "invalid", "error": str(exc)},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    sys.exit(main())
