"""Deterministic local-to-online correlation and benchmark calibration engine.

Pure Python (zero LLM, zero external runtime dependencies).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Literal

CorrelationStatus = Literal["UNVERIFIED", "HEALTHY", "WARN", "CALIBRATE_BENCH"]

MIN_CORRELATION_SAMPLES = 3
CONSECUTIVE_COUNTEREXAMPLE_LIMIT = 2
CALIBRATE_RHO_THRESHOLD = 0.30
HEALTHY_RHO_THRESHOLD = 0.50

COUNTEREXAMPLE_LOCAL_PROXY_THRESHOLD = 1.01
COUNTEREXAMPLE_HV_DROP_THRESHOLD = 0.01
COUNTEREXAMPLE_EST_HID_DROP_THRESHOLD = 0.3


@dataclass(frozen=True, slots=True)
class CorrelationAssessment:
    """Result of evaluating local-benchmark vs online-score correlation."""

    rho: float | None
    tau: float | None
    sample_count: int
    consecutive_counterexamples: int
    status: CorrelationStatus
    needs_calibration: bool
    reason: str


def _all_finite(values: list[float]) -> bool:
    return all(math.isfinite(v) for v in values)


def _average_ranks(values: list[float]) -> list[float]:
    """Return 1-based ranks with exact average tie-ranking."""
    n = len(values)
    order = sorted(range(n), key=lambda idx: values[idx])
    ranks = [0.0] * n
    i = 0
    while i < n:
        j = i
        v = values[order[i]]
        while j + 1 < n and values[order[j + 1]] == v:
            j += 1
        avg_rank = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = avg_rank
        i = j + 1
    return ranks


def spearman_rho(xs: list[float], ys: list[float]) -> float | None:
    """Compute exact Spearman rank correlation with average tie-ranking.

    Returns ``None`` if fewer than 3 points are provided, any value is non-finite,
    or either sequence has zero variance.
    """
    if len(xs) != len(ys):
        raise ValueError("xs and ys must have the same length")
    n = len(xs)
    if n < MIN_CORRELATION_SAMPLES:
        return None
    if not (_all_finite(xs) and _all_finite(ys)):
        return None

    rx = _average_ranks(xs)
    ry = _average_ranks(ys)

    mean_x = sum(rx) / n
    mean_y = sum(ry) / n
    dx = [r - mean_x for r in rx]
    dy = [r - mean_y for r in ry]

    var_x = sum(a * a for a in dx)
    var_y = sum(b * b for b in dy)
    if var_x <= 0.0 or var_y <= 0.0:
        return None

    cov = sum(a * b for a, b in zip(dx, dy, strict=True))
    rho = cov / math.sqrt(var_x * var_y)
    return max(-1.0, min(1.0, rho))


def kendall_tau(xs: list[float], ys: list[float]) -> float | None:
    """Compute exact Kendall's tau-b rank correlation handling ties.

    Returns ``None`` if fewer than 3 points are provided, any value is non-finite,
    or the tie-adjusted denominator is zero.
    """
    if len(xs) != len(ys):
        raise ValueError("xs and ys must have the same length")
    n = len(xs)
    if n < MIN_CORRELATION_SAMPLES:
        return None
    if not (_all_finite(xs) and _all_finite(ys)):
        return None

    concordant = 0
    discordant = 0
    ties_x = 0
    ties_y = 0
    ties_xy = 0

    for i in range(n - 1):
        xi = xs[i]
        yi = ys[i]
        for j in range(i + 1, n):
            dx = xi - xs[j]
            dy = yi - ys[j]
            if dx == 0.0 and dy == 0.0:
                ties_xy += 1
            elif dx == 0.0:
                ties_x += 1
            elif dy == 0.0:
                ties_y += 1
            elif (dx > 0.0 and dy > 0.0) or (dx < 0.0 and dy < 0.0):
                concordant += 1
            else:
                discordant += 1

    total_pairs = n * (n - 1) // 2
    denom_x = total_pairs - (ties_x + ties_xy)
    denom_y = total_pairs - (ties_y + ties_xy)
    if denom_x <= 0 or denom_y <= 0:
        return None

    tau = (concordant - discordant) / math.sqrt(denom_x * denom_y)
    return max(-1.0, min(1.0, tau))


def _trailing_true_count(flags: list[bool]) -> int:
    count = 0
    for flag in reversed(flags):
        if flag:
            count += 1
        else:
            break
    return count


def assess_correlation(
    points: list[tuple[float, float]],
    counterexample_flags: list[bool],
) -> CorrelationAssessment:
    """Assess local-vs-online correlation health and calibration trigger state."""
    sample_count = len(points)
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    rho = spearman_rho(xs, ys)
    tau = kendall_tau(xs, ys)
    consecutive = _trailing_true_count(counterexample_flags)

    if consecutive >= CONSECUTIVE_COUNTEREXAMPLE_LIMIT:
        rho_note = f", rho={rho:.3f}" if rho is not None else ""
        return CorrelationAssessment(
            rho=rho,
            tau=tau,
            sample_count=sample_count,
            consecutive_counterexamples=consecutive,
            status="CALIBRATE_BENCH",
            needs_calibration=True,
            reason=(
                f"{consecutive} consecutive counterexamples detected "
                f"(>= {CONSECUTIVE_COUNTEREXAMPLE_LIMIT}{rho_note}); "
                "local benchmark calibration required."
            ),
        )

    if sample_count < MIN_CORRELATION_SAMPLES:
        return CorrelationAssessment(
            rho=rho,
            tau=tau,
            sample_count=sample_count,
            consecutive_counterexamples=consecutive,
            status="UNVERIFIED",
            needs_calibration=False,
            reason=(
                f"Insufficient paired samples ({sample_count} < "
                f"{MIN_CORRELATION_SAMPLES}) to assess correlation."
            ),
        )

    if rho is None:
        return CorrelationAssessment(
            rho=None,
            tau=tau,
            sample_count=sample_count,
            consecutive_counterexamples=consecutive,
            status="UNVERIFIED",
            needs_calibration=False,
            reason="Zero variance or non-finite values in paired samples; correlation undefined.",
        )

    if rho < CALIBRATE_RHO_THRESHOLD:
        return CorrelationAssessment(
            rho=rho,
            tau=tau,
            sample_count=sample_count,
            consecutive_counterexamples=consecutive,
            status="CALIBRATE_BENCH",
            needs_calibration=True,
            reason=(
                f"Spearman rho={rho:.3f} fell below {CALIBRATE_RHO_THRESHOLD:.2f}; "
                "local benchmark calibration required."
            ),
        )

    if rho >= HEALTHY_RHO_THRESHOLD:
        return CorrelationAssessment(
            rho=rho,
            tau=tau,
            sample_count=sample_count,
            consecutive_counterexamples=consecutive,
            status="HEALTHY",
            needs_calibration=False,
            reason=(
                f"Spearman rho={rho:.3f} >= {HEALTHY_RHO_THRESHOLD:.2f} with "
                f"{consecutive} trailing counterexamples."
            ),
        )

    return CorrelationAssessment(
        rho=rho,
        tau=tau,
        sample_count=sample_count,
        consecutive_counterexamples=consecutive,
        status="WARN",
        needs_calibration=False,
        reason=(
            f"Spearman rho={rho:.3f} in warning band "
            f"[{CALIBRATE_RHO_THRESHOLD:.2f}, {HEALTHY_RHO_THRESHOLD:.2f})."
        ),
    )


def detect_counterexample(
    local_proxy: float | None,
    prev_hv: float | None,
    new_hv: float | None,
    prev_est_hid: float | None,
    new_est_hid: float | None,
) -> bool:
    """Detect whether a local speedup regressed online H/V or estimated hidden score."""
    if local_proxy is None or not math.isfinite(local_proxy):
        return False
    if local_proxy <= COUNTEREXAMPLE_LOCAL_PROXY_THRESHOLD:
        return False

    hv_regressed = (
        prev_hv is not None
        and new_hv is not None
        and math.isfinite(prev_hv)
        and math.isfinite(new_hv)
        and new_hv < prev_hv - COUNTEREXAMPLE_HV_DROP_THRESHOLD
    )
    hid_regressed = (
        prev_est_hid is not None
        and new_est_hid is not None
        and math.isfinite(prev_est_hid)
        and math.isfinite(new_est_hid)
        and new_est_hid < prev_est_hid - COUNTEREXAMPLE_EST_HID_DROP_THRESHOLD
    )
    return hv_regressed or hid_regressed


def build_calibration_task(
    op_slug: str,
    counterexamples: list[dict[str, Any]],
    rho: float | None,
    tau: float | None,
) -> dict[str, Any]:
    """Build a deterministic CALIBRATE_BENCH task specification for the local agent."""
    return {
        "task_type": "CALIBRATE_BENCH",
        "op_slug": op_slug,
        "priority": "HIGH",
        "status": "CALIBRATE_BENCH",
        "metrics": {
            "spearman_rho": rho,
            "kendall_tau": tau,
            "counterexample_count": len(counterexamples),
            "target_rho": HEALTHY_RHO_THRESHOLD,
        },
        "counterexamples": list(counterexamples),
        "inspection_checklist": [
            {
                "id": "cold_l2_host_table",
                "title": "Cold L2 host table and cache behavior",
                "focus": (
                    "Compare cold-cache (#0) vs warm-cache latency, host tiling lookup "
                    "tables, and L2 residency effects that warm-only local loops mask."
                ),
            },
            {
                "id": "hot_kernel_text_l1i",
                "title": "Hot-kernel .text bloat and L1I misses",
                "focus": (
                    "Inspect ELF .text size growth, template specialization fan-out, and "
                    "unroll inflation causing instruction-cache (L1I) misses on NPU."
                ),
            },
            {
                "id": "set_data_size_h2d",
                "title": "SetDataSize and H2D / launch overhead",
                "focus": (
                    "Check tiling struct SetDataSize footprint, H2D copy latency, and "
                    "host-side launch overhead on tiny and small shapes."
                ),
            },
            {
                "id": "missing_boundary_shapes",
                "title": "Missing boundary and non-aligned shapes",
                "focus": (
                    "Identify unaligned dimensions, extreme aspect ratios, degenerate "
                    "batch/length combinations, and hidden shape regimes absent locally."
                ),
            },
        ],
        "required_actions": [
            "Inspect source diffs and telemetry across the counterexample revisions against the 4 checklist dimensions.",
            "Add cold-run probes, launch/H2D overhead timing, and missing boundary shapes to the local benchmark suite.",
            f"Re-score historical revisions on the calibrated benchmark and verify Spearman rho >= {HEALTHY_RHO_THRESHOLD:.2f}.",
            "Call wf_report_calibration with the updated benchmark metadata, new rho/tau, and added shapes.",
        ],
        "completion_tool": "wf_report_calibration",
        "target_rho": HEALTHY_RHO_THRESHOLD,
    }
