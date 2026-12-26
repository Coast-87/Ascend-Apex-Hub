"""Read-only, page-scoped provenance for the shared probe ledger."""

from __future__ import annotations

import math
import sys
from collections import defaultdict
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.platform.models import JudgeSubmission, ProbeFact, ProbeRecord
from app.platform.research.scoring import score_point

ReviewMode = Literal["evidence", "log1p5_5_of_50"]


def _positive(value: Any) -> bool:
    return type(value) in (int, float) and value > 0 and value <= sys.float_info.max


def _scenario(sub: JudgeSubmission) -> dict[str, Any]:
    """Opt-in historical scenario. Never substitute for est_hid or node-speed metrics."""
    times, best = sub.vis_times_json, sub.best_times_json
    if (
        not isinstance(times, dict)
        or not isinstance(best, dict)
        or len(times) != 5
        or times.keys() != best.keys()
    ):
        return {"unavailable": "incomplete_or_unmatched_points"}
    if any(
        not isinstance(k, str)
        or not k.strip()
        or not _positive(times[k])
        or not _positive(best[k])
        for k in times
    ):
        return {"unavailable": "invalid_point"}
    score = sub.score
    if type(score) not in (int, float) or not 0 <= score <= 100:
        return {"unavailable": "invalid_total"}
    rule = {"base": 1.5, "cap": 100, "formula": "log"}
    points = {k: score_point(times[k], best[k], rule) for k in sorted(times)}
    public = math.fsum(points.values()) / 50
    hidden = score - public
    # Totals can be displayed at two decimals. Preserve the raw residual on rounding edges.
    if hidden < -0.005 or hidden > 90.005:
        return {"unavailable": "inconsistent_total"}
    return {
        "total": score,
        "public_points": {
            k: {"time": times[k], "tbest": best[k], "score": round(value, 6)}
            for k, value in points.items()
        },
        "public_mean": round(public * 10, 6),
        "public_contribution": round(public, 6),
        "hidden_remainder": round(hidden, 6),
        "hidden_mean": round(hidden * 50 / 45, 6),
    }


def _source_state(record: ProbeRecord) -> str:
    if record.status != "completed":
        return "not_completed"
    if record.is_noise_only:
        return "noise_only"
    if "_judge_sample" in (record.raw_metrics_json or {}):
        return "attempt"
    if record.total_attempts > 1:
        return "aggregate"
    return "completed"


def _receipt(record: ProbeRecord, sub: JudgeSubmission | None) -> str | None:
    """A free-form submission_id on a manually reported probe is not a binding."""
    if (
        not sub
        or sub.space_id != record.space_id
        or sub.op_slug != record.op_slug
        or not sub.submission_id
        or sub.submission_id != record.submission_id
    ):
        return "unbound"
    if record.judge_submission_id is not None:
        if record.judge_submission_id != sub.id:
            return "receipt_mismatch"
    elif not record.run_id or sub.run_id != record.run_id or sub.total_attempts != 1:
        return "unbound"
    if (
        record.run_id != sub.run_id
        or sub.action != "probe"
        or sub.target_kind != "probe"
        or record.attempt_no != sub.attempt_no
        or record.total_attempts != sub.total_attempts
        or not 1 <= sub.attempt_no <= sub.total_attempts
        or sub.queue_status != "completed"
        or (sub.status or "").strip().lower() not in ("pass", "accepted")
    ):
        return "ineligible_receipt"
    if record.score != sub.score or record.vis_times_json != sub.vis_times_json:
        return "measurement_mismatch"
    return None


def build_review(
    session: Session,
    space_id: UUID,
    records: list[ProbeRecord],
    facts: list[ProbeFact],
    mode: ReviewMode,
) -> dict[str, Any]:
    """Resolve batched references even when facts and records fall on different pages."""
    live = [
        f
        for f in facts
        if f.space_id == space_id and f.status in ("pinned", "verified")
    ]
    sources = {r.id: r for r in records if r.space_id == space_id}
    missing = {f.probe_record_id for f in live if f.probe_record_id} - sources.keys()
    if missing:
        sources.update(
            (r.id, r)
            for r in session.scalars(
                select(ProbeRecord).where(
                    ProbeRecord.space_id == space_id,
                    ProbeRecord.id.in_(missing),
                    ProbeRecord.op_slug.in_({f.op_slug for f in live}),
                )
            )
        )
    by_record: dict[UUID, list[str]] = defaultdict(list)
    unlinked = []
    for f in live:
        source = sources.get(f.probe_record_id)
        if source is None or source.op_slug != f.op_slug:
            unlinked.append(str(f.id))
        else:
            by_record[source.id].append(str(f.id))
    included = {r.id for r in records if r.space_id == space_id} | set(by_record)
    chosen = [r for r in sources.values() if r.id in included]
    ids = {r.submission_id for r in chosen if r.submission_id}
    receipts = {}
    if ids:
        receipts = {
            (s.op_slug, s.submission_id): s
            for s in session.scalars(
                select(JudgeSubmission).where(
                    JudgeSubmission.space_id == space_id,
                    JudgeSubmission.submission_id.in_(ids),
                    JudgeSubmission.op_slug.in_({r.op_slug for r in chosen}),
                )
            )
        }
    groups: dict[str, dict[str, Any]] = {}
    for r in chosen:
        state = _source_state(r)
        sub = receipts.get((r.op_slug, r.submission_id))
        reason = _receipt(r, sub) if state in ("completed", "attempt") else state
        key = f"receipt:{sub.id}" if sub and not reason else f"record:{r.id}"
        if key not in groups:
            group: dict[str, Any] = {
                "op_slug": r.op_slug,
                "records": [],
                "bound": not reason,
            }
            if reason:
                group["reason"] = reason
            elif sub:
                group["submission_id"] = sub.submission_id
                group["reported_at"] = (
                    sub.reported_at.isoformat() if sub.reported_at else None
                )
                if mode == "log1p5_5_of_50":
                    group["scenario"] = _scenario(sub)
            groups[key] = group
        groups[key]["records"].append(
            {"id": str(r.id), "state": state, "fact_ids": by_record.get(r.id, [])}
        )
    return {
        "scope": "returned_records_and_non_deprecated_fact_sources",
        "mode": mode,
        "linked_receipt_count": sum(g["bound"] for g in groups.values()),
        "unlinked_fact_ids": unlinked,
        "sources": list(groups.values()),
        "limits": "Receipt linkage does not verify hits, attributes, independence or group contributions.",
    }
