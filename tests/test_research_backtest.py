"""Rolling calibration must agree with fitting each held-out pair separately."""

from datetime import UTC, datetime, timedelta
from statistics import mean

import pytest

from app.platform.research import scoring


def time_at(hour):
    return (datetime(2025, 1, 1, tzinfo=UTC) + timedelta(hours=hour)).isoformat()


def history(size):
    segment = dict.fromkeys(scoring.SEGMENT, "synthetic")
    segment["window"] = [41, 80]
    return [
        dict(
            segment,
            baseline_hash="base",
            candidate_hash=f"v{i}",
            data_cutoff=time_at(2 * i),
            available_at=time_at(2 * i + 1),
            raw_delta=(-1) ** i * (i + 0.25),
            delta_estimate=1,
            actual_delta=i - 2.0,
        )
        for i in range(size)
    ]


def test_rolling_fits_preserve_input_order_and_exclude_reused_versions():
    rows = history(12)
    rows[0]["baseline_hash"] = "v8"
    rows[1]["available_at"] = time_at(10)  # Not usable at the equal cutoff.
    rows[2]["baseline_hash"] = "v2"  # An identical pair is never training data.
    rows[6]["data_cutoff"] = rows[5]["data_cutoff"]
    rows[9].update(baseline_hash="other", candidate_hash="v4")
    rows = rows[1::2] + rows[::2]
    expected = []
    for t in sorted(rows, key=lambda row: scoring.stamp(row["data_cutoff"])):
        fit = scoring.calibrate(rows, t)
        if "slope" not in fit:
            continue
        p = fit["slope"] * t["raw_delta"]
        actual = t["actual_delta"]
        expected.append(
            dict(
                target=t["candidate_hash"],
                n=fit["n"],
                actual=actual,
                predicted=p,
                error=p - actual,
                m0_error=-actual,
                direction_match=p * actual > 0 or p == actual == 0,
            )
        )
    result = scoring.backtest(rows + [{"submission_type": "diagnostic"}])
    assert result["rows"] == expected
    assert result["mae"] == mean(abs(r["error"]) for r in expected)


def test_backtest_parses_each_timestamp_once_for_new_candidates(monkeypatch):
    rows = history(80)
    parse = scoring.stamp
    calls = 0

    def counted(value):
        nonlocal calls
        calls += 1
        return parse(value)

    monkeypatch.setattr(scoring, "stamp", counted)
    result = scoring.backtest(rows)
    assert result["evaluated_pairs"] == len(rows) - 3
    assert calls == 2 * len(rows)


def test_backtest_does_not_reject_unused_fields_or_mask_an_earlier_error():
    rows = history(3)
    del rows[-1]["actual_delta"]
    assert scoring.backtest(rows) == scoring.unavailable("无可回测的独立版本对")
    rows.append(history(4)[-1])
    with pytest.raises(KeyError, match="actual_delta"):
        scoring.backtest(rows)
    rows[0]["available_at"] = rows[0]["data_cutoff"]
    rows[-1]["available_at"] = "invalid"
    with pytest.raises(ValueError, match="目标实分在回测截止前已知"):
        scoring.backtest(rows)


def test_backtest_keeps_zero_denominator_and_pair_guards():
    rows = history(6)
    for r in rows:
        r["raw_delta"] = 0
    assert scoring.backtest(rows) == scoring.unavailable("无可回测的独立版本对")
    rows[-1].update(baseline_hash="v0", candidate_hash="base")
    assert scoring.backtest(rows) == scoring.unavailable(
        "存在重复版本对，须先按既定口径聚合"
    )
    rows[-1]["model"] = "other"
    assert scoring.backtest(rows) == scoring.unavailable(
        "请按算子、架构、时期、面板、窗口与模型分组回测"
    )
