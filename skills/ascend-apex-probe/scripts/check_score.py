"""离线复核等权、百分制、无附加分的公开点。无默认规则，无远程客户端。"""

import argparse
import json
import math
from pathlib import Path
from typing import Any

from probe_math import MODELS, hidden_mean, point_score


def _reading(value):
    if isinstance(value, bool):
        return None
    try:
        n = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return n if math.isfinite(n) else None


def _compute_row_metrics(
    row: dict[str, Any],
    tbest: list[float | None],
    total_cases: int | None,
    score_model: str | None = None,
) -> dict[str, Any]:
    tbest = [_reading(x) for x in tbest]
    vis_n = len(tbest)
    score = _reading(row.get("score"))
    res = row.get("result") or []
    vis_t = [
        _reading(item.get("time")) if isinstance(item, dict) else None for item in res
    ]
    vis_t.extend([None] * (vis_n - len(vis_t)))
    vis_s = [
        point_score(score_model, b, t) if score_model else None
        for b, t in zip(tbest, vis_t)
    ]
    vis_missing = sum(not b or b <= 0 or not t or t <= 0 for b, t in zip(tbest, vis_t))
    issues = []
    if not score_model:
        issues.append("计分式未确认")
    if not vis_n or len(res) != vis_n or vis_missing:
        issues.append("公开点不齐或 TBest 与耗时未对齐")
    if type(total_cases) is not int or total_cases <= vis_n:
        issues.append("无可靠隐藏点分母")
    if score is None or not 0 <= score <= 100:
        issues.append("总分缺失或越界")
    if row.get("status") and str(row["status"]).lower() not in {"pass", "accepted"}:
        issues.append("非通过记录")
    vis_avg = (
        sum(vis_s) / vis_n
        if vis_n and len(res) == vis_n and None not in vis_s
        else None
    )
    est_hid = hidden_mean(score, vis_s, total_cases) if not issues else None
    if est_hid is not None and not 0 <= est_hid <= 100:
        issues.append("反算越界，检查舍入、分母或模型")
        est_hid = None
    return dict(
        score=score,
        score_model=score_model,
        vis_s=vis_s,
        vis_missing=vis_missing,
        issues=issues,
        vis_avg=vis_avg,
        est_hid=est_hid,
        vis_t=vis_t,
        vis_n=vis_n,
        total_cases=total_cases,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("--score-model", choices=sorted(MODELS))
    args = parser.parse_args()
    data = json.loads(args.snapshot.read_text(encoding="utf-8-sig"))
    best = data["best"]
    times = data["times"]
    if (
        not isinstance(best, dict)
        or not isinstance(times, dict)
        or best.keys() != times.keys()
    ):
        parser.error("公开点 ID 不一致")
    row = {
        "result": [{"time": times[key]} for key in best],
        "score": data.get("score"),
        "status": data.get("status", "unknown"),
    }
    result = _compute_row_metrics(
        row, list(best.values()), data.get("total_cases"), args.score_model
    )
    print(
        json.dumps(
            dict(result, public_ids=list(best)), ensure_ascii=False, allow_nan=False
        )
    )
    return int(bool(result["issues"]))


if __name__ == "__main__":
    raise SystemExit(main())
