"""CANNJudge submission queue, 6-condition auto-promote, auto-rollback, and correlation gating (0-LLM).

SECURITY INVARIANT: Zero CANNJudge cookies are ever accepted, persisted, or logged.
Only non-secret submitter metadata (label, kind, daily_used, daily_limit, cookie_expires_at) is stored.
"""

from __future__ import annotations

import math
import statistics
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

from sqlalchemy import case, select
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.platform.correlation import (
    assess_correlation,
    build_calibration_task,
    detect_counterexample,
)
from app.platform.events import emit_activity
from app.platform.models import (
    ActivityEvent,
    BucketLease,
    ExperimentRun,
    JudgeSubmission,
    JudgeSubmitter,
    OpBucket,
    OpConfig,
    OpSnapshot,
    OpState,
)
from app.platform.ranking import compute_op_roi

COOLDOWN_SECONDS = 180
DEFAULT_MAIN_DROP_ROLLBACK = 1.5
COOKIE_EXPIRY_WARN_HOURS = 48
COOKIE_EXPIRY_WARN_COOLDOWN_HOURS = 6

VALID_SUBMITTER_KINDS = frozenset({"main", "probe"})
VALID_SUBMITTER_STATUS = frozenset({"online", "offline", "cooldown"})
_POLICY_ONLY_BLOCKERS = frozenset(
    {
        "auto_promote_disabled",
        "rollback_locked",
        "main_submitter_quota_or_unavailable",
    }
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _record_rule_feedback(
    session: Session,
    space_id: UUID,
    *,
    rule_ids: list[str],
    succeeded: bool,
    is_counterexample: bool = False,
) -> None:
    if not rule_ids:
        return
    try:
        from app.platform import skill_engine
    except ImportError:
        return
    skill_engine.record_rule_feedback(
        session,
        space_id,
        rule_ids,
        succeeded=succeeded,
        is_counterexample=is_counterexample,
    )


def _trigger_skill_evolution(session: Session, space_id: UUID) -> None:
    try:
        from app.platform import skill_engine
    except ImportError:
        return
    skill_engine.evolve_skills(session, space_id)


def _cooldown_remaining(submitter: JudgeSubmitter, now: datetime) -> int:
    if submitter.last_submit_at is None:
        return 0
    elapsed = (now - submitter.last_submit_at).total_seconds()
    return max(0, int(math.ceil(COOLDOWN_SECONDS - elapsed)))


def _is_cookie_expiring_soon(cookie_expires_at: datetime | None, now: datetime) -> bool:
    if cookie_expires_at is None:
        return False
    return (cookie_expires_at - now) <= timedelta(hours=COOKIE_EXPIRY_WARN_HOURS)


_ACTION_ZH: dict[str, str] = {
    "probe": "探针提测",
    "promote_main": "主号晋升",
    "rollback_main": "主号回滚",
}

_PROBE_REASON_ZH: dict[str, str] = {
    "no_completed_probe_submissions": "无已完成探针记录",
    "probe_not_all_pass": "探针未全部 Pass",
    "insufficient_probe_score_gain": "探针提分未达最小增益阈值",
    "hv_regression": "h/v 出现回退",
    "local_gates_not_all_passed": "本地三项门禁未全通过",
    "missing_golden_rollback_snapshot": "缺少金基线回滚快照",
    "auto_promote_disabled": "未开启自动晋升",
    "rollback_locked": "回滚保护锁开启",
    "main_submitter_quota_or_unavailable": "主号配额不足或离线",
}


def _format_probe_reason_zh(reason: str) -> str:
    if reason in _PROBE_REASON_ZH:
        return _PROBE_REASON_ZH[reason]
    if reason.startswith("incomplete_probe_attempts:"):
        return f"探针复测未完整完成（{reason.split(':', 1)[1]}）"
    if reason.startswith("stale_base_rev:"):
        return f"base_rev 已落后（{reason.split(':', 1)[1]}）"
    return reason


def _check_cookie_expiry_warning(
    session: Session,
    space_id: UUID,
    submitter: JudgeSubmitter,
    *,
    now: datetime,
    actor_name: str = "提测仲裁",
) -> bool:
    if not _is_cookie_expiring_soon(submitter.cookie_expires_at, now):
        return False
    assert submitter.cookie_expires_at is not None
    expiry_iso = submitter.cookie_expires_at.isoformat()
    recent_warn = session.scalar(
        select(ActivityEvent.id)
        .where(
            ActivityEvent.space_id == space_id,
            ActivityEvent.kind == "judge.cookie_expiring",
            ActivityEvent.payload_json["submitter_id"].as_string() == str(submitter.id),
            ActivityEvent.payload_json["cookie_expires_at"].as_string() == expiry_iso,
            ActivityEvent.created_at
            >= now - timedelta(hours=COOKIE_EXPIRY_WARN_COOLDOWN_HOURS),
        )
        .limit(1)
    )
    if recent_warn is not None:
        return False
    hours_left = round((submitter.cookie_expires_at - now).total_seconds() / 3600.0, 1)
    kind_zh = "主号" if submitter.kind == "main" else "探针号"
    emit_activity(
        session,
        space_id=space_id,
        actor_name=actor_name,
        kind="judge.cookie_expiring",
        severity="warn",
        summary=(
            f"提测端 {submitter.label}（{kind_zh}）本地 Cookie 将于 {hours_left} 小时后过期，"
            "请及时刷新会话"
        ),
        payload={
            "submitter_id": str(submitter.id),
            "label": submitter.label,
            "kind": submitter.kind,
            "hours_remaining": hours_left,
            "cookie_expires_at": expiry_iso,
        },
    )
    return True


def _serialize_submitter(submitter: JudgeSubmitter, now: datetime) -> dict[str, Any]:
    cooldown_rem = _cooldown_remaining(submitter, now)
    return {
        "id": str(submitter.id),
        "space_id": str(submitter.space_id),
        "kind": submitter.kind,
        "label": submitter.label,
        "owner_user_id": str(submitter.owner_user_id)
        if submitter.owner_user_id
        else None,
        "cookie_expires_at": submitter.cookie_expires_at.isoformat()
        if submitter.cookie_expires_at
        else None,
        "cookie_expiring_soon": _is_cookie_expiring_soon(
            submitter.cookie_expires_at, now
        ),
        "daily_used": submitter.daily_used,
        "daily_limit": submitter.daily_limit,
        "last_submit_at": submitter.last_submit_at.isoformat()
        if submitter.last_submit_at
        else None,
        "cooldown_remaining_seconds": cooldown_rem,
        "last_heartbeat": submitter.last_heartbeat.isoformat()
        if submitter.last_heartbeat
        else None,
        "status": submitter.status,
        "created_at": submitter.created_at.isoformat()
        if submitter.created_at
        else None,
    }


def _serialize_submission(sub: JudgeSubmission) -> dict[str, Any]:
    return {
        "id": str(sub.id),
        "op_slug": sub.op_slug,
        "run_id": str(sub.run_id) if sub.run_id else None,
        "submitter_id": str(sub.submitter_id) if sub.submitter_id else None,
        "action": sub.action,
        "target_kind": sub.target_kind,
        "snapshot_id": str(sub.snapshot_id) if sub.snapshot_id else None,
        "queue_status": sub.queue_status,
        "submission_id": sub.submission_id,
        "status": sub.status,
        "score": sub.score,
        "vis_times": dict(sub.vis_times_json or {}),
        "best_times": dict(sub.best_times_json or {}),
        "est_hid": sub.est_hid,
        "hv": sub.hv,
        "attempt_no": sub.attempt_no,
        "total_attempts": sub.total_attempts,
        "error_message": sub.error_message,
        "created_at": sub.created_at.isoformat() if sub.created_at else None,
        "dispatched_at": sub.dispatched_at.isoformat() if sub.dispatched_at else None,
        "reported_at": sub.reported_at.isoformat() if sub.reported_at else None,
    }


def register_submitter(
    session: Session,
    space_id: UUID,
    *,
    kind: str,
    label: str,
    owner_user_id: UUID | None = None,
    cookie_expires_at: datetime | None = None,
    daily_used: int = 0,
    daily_limit: int = 50,
    actor_name: str = "提测仲裁",
) -> dict[str, Any]:
    """Register or update a local CANNJudge submitter daemon (metadata only, zero cookies)."""
    if kind not in VALID_SUBMITTER_KINDS:
        raise ApiError(
            422,
            "INVALID_SUBMITTER_KIND",
            f"Submitter kind must be 'main' or 'probe', got '{kind}'",
        )
    clean_label = (label or "").strip()[:80]
    if not clean_label:
        raise ApiError(422, "INVALID_SUBMITTER_LABEL", "Submitter label is required")

    now = _utcnow()
    submitter = session.scalar(
        select(JudgeSubmitter).where(
            JudgeSubmitter.space_id == space_id,
            JudgeSubmitter.label == clean_label,
        )
    )
    if submitter is None:
        submitter = JudgeSubmitter(
            space_id=space_id,
            kind=kind,
            label=clean_label,
            owner_user_id=owner_user_id,
            cookie_expires_at=cookie_expires_at,
            daily_used=max(0, int(daily_used)),
            daily_limit=max(1, int(daily_limit)),
            status="online",
            last_heartbeat=now,
        )
        session.add(submitter)
    else:
        submitter.kind = kind
        if owner_user_id is not None:
            submitter.owner_user_id = owner_user_id
        if cookie_expires_at is not None:
            submitter.cookie_expires_at = cookie_expires_at
        submitter.daily_used = max(0, int(daily_used))
        submitter.daily_limit = max(1, int(daily_limit))
        submitter.last_heartbeat = now
        submitter.status = (
            "cooldown" if _cooldown_remaining(submitter, now) > 0 else "online"
        )

    session.flush()
    _check_cookie_expiry_warning(
        session, space_id, submitter, now=now, actor_name=actor_name
    )
    kind_zh = "主号" if kind == "main" else "探针号"
    emit_activity(
        session,
        space_id=space_id,
        actor_name=actor_name,
        kind="judge.submitter_registered",
        severity="info",
        summary=f"提测端 {clean_label}（{kind_zh}）已注册上线",
        payload={
            "submitter_id": str(submitter.id),
            "label": clean_label,
            "kind": kind,
            "daily_used": submitter.daily_used,
            "daily_limit": submitter.daily_limit,
        },
    )
    return _serialize_submitter(submitter, now)


def heartbeat_submitter(
    session: Session,
    space_id: UUID,
    submitter_id: UUID,
    *,
    cookie_expires_at: datetime | None = None,
    daily_used: int | None = None,
    daily_limit: int | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    """Update submitter heartbeat/quota metadata and emit a warning if cookie expires within 48h."""
    submitter = session.scalar(
        select(JudgeSubmitter).where(
            JudgeSubmitter.space_id == space_id,
            JudgeSubmitter.id == submitter_id,
        )
    )
    if submitter is None:
        raise ApiError(
            404,
            "SUBMITTER_NOT_FOUND",
            f"Judge submitter '{submitter_id}' was not found",
        )

    now = _utcnow()
    submitter.last_heartbeat = now
    if cookie_expires_at is not None:
        submitter.cookie_expires_at = cookie_expires_at
    if daily_used is not None:
        submitter.daily_used = max(0, int(daily_used))
    if daily_limit is not None:
        submitter.daily_limit = max(1, int(daily_limit))

    if status is not None:
        if status not in VALID_SUBMITTER_STATUS:
            raise ApiError(
                422, "INVALID_SUBMITTER_STATUS", f"Invalid status '{status}'"
            )
        submitter.status = status
    else:
        submitter.status = (
            "cooldown" if _cooldown_remaining(submitter, now) > 0 else "online"
        )

    session.flush()
    _check_cookie_expiry_warning(session, space_id, submitter, now=now)
    return _serialize_submitter(submitter, now)


def enqueue_probe_submission(
    session: Session,
    space_id: UUID,
    run: ExperimentRun,
    *,
    expected_gain: float | None = None,
) -> list[JudgeSubmission]:
    """Enqueue 1..3 probe submissions for median denoising based on expected gain & bucket band."""
    bucket = session.get(OpBucket, run.bucket_id) if run.bucket_id is not None else None
    if expected_gain is not None and 0.5 <= float(expected_gain) <= 2.5:
        total_attempts = 3 if (bucket is not None and bucket.size_band == "TINY") else 2
    else:
        total_attempts = 1

    rows: list[JudgeSubmission] = []
    for attempt_no in range(1, total_attempts + 1):
        row = JudgeSubmission(
            space_id=space_id,
            op_slug=run.op_slug,
            run_id=run.id,
            action="probe",
            target_kind="probe",
            snapshot_id=run.snapshot_id,
            queue_status="queued",
            attempt_no=attempt_no,
            total_attempts=total_attempts,
        )
        session.add(row)
        rows.append(row)

    session.flush()
    return rows


def evaluate_auto_promote_main(
    session: Session, space_id: UUID, run: ExperimentRun
) -> tuple[bool, list[str]]:
    """Evaluate all 6 hard conditions required before automatically promoting a run to main judge."""
    op_cfg = session.scalar(
        select(OpConfig).where(
            OpConfig.space_id == space_id, OpConfig.op_slug == run.op_slug
        )
    )
    op_state = session.scalar(
        select(OpState).where(
            OpState.space_id == space_id, OpState.op_slug == run.op_slug
        )
    )
    if op_cfg is None or op_state is None:
        return (False, ["op_not_found"])

    failed_reasons: list[str] = []

    # Condition 1: All completed probe submissions for this run have status == "Pass" (>= 1 completed)
    probes = list(
        session.scalars(
            select(JudgeSubmission).where(
                JudgeSubmission.space_id == space_id,
                JudgeSubmission.run_id == run.id,
                JudgeSubmission.action == "probe",
            )
        ).all()
    )
    completed_probes = [p for p in probes if p.queue_status == "completed"]
    if not completed_probes:
        failed_reasons.append("no_completed_probe_submissions")
    else:
        expected_attempts = max((p.total_attempts for p in probes), default=1)
        if len(completed_probes) < expected_attempts:
            failed_reasons.append(
                f"incomplete_probe_attempts:{len(completed_probes)}/{expected_attempts}"
            )
        if any(p.status != "Pass" for p in completed_probes):
            failed_reasons.append("probe_not_all_pass")

    # Condition 2: probe_median_score > main_best_score + min_gain AND hv >= main_best_hv
    if (
        run.probe_median_score is None
        or not math.isfinite(run.probe_median_score)
        or run.probe_median_score <= (op_state.main_best_score + op_cfg.min_gain)
    ):
        failed_reasons.append("insufficient_probe_score_gain")
    if (run.hv or 0.0) < (op_state.main_best_hv or 0.0):
        failed_reasons.append("hv_regression")

    # Condition 3: run.base_rev == op_state.base_rev
    if run.base_rev != op_state.base_rev:
        failed_reasons.append(f"stale_base_rev:{run.base_rev}!={op_state.base_rev}")

    # Condition 4: All 3 local gates passed
    if not (
        run.guard_passed is True
        and run.accuracy_passed is True
        and run.sanitizer_passed is True
    ):
        failed_reasons.append("local_gates_not_all_passed")

    # Condition 5: Online main submitter exists respecting daily_reserve_count
    # Enforce: daily_used + 1 <= daily_limit - daily_reserve_count
    main_submitters = list(
        session.scalars(
            select(JudgeSubmitter).where(
                JudgeSubmitter.space_id == space_id,
                JudgeSubmitter.kind == "main",
                JudgeSubmitter.status.in_(("online", "cooldown")),
            )
        ).all()
    )
    has_quota_submitter = any(
        (sub.daily_used + 1) <= (sub.daily_limit - op_cfg.daily_reserve_count)
        for sub in main_submitters
    )
    if not has_quota_submitter:
        failed_reasons.append("main_submitter_quota_or_unavailable")

    # Condition 6: Golden rollback snapshot exists with non-empty SHA-256 + auto_promote enabled & unlocked
    if not op_cfg.auto_promote_main:
        failed_reasons.append("auto_promote_disabled")
    if op_cfg.rollback_locked:
        failed_reasons.append("rollback_locked")
    best_snap = (
        session.get(OpSnapshot, op_state.best_snapshot_id)
        if op_state.best_snapshot_id is not None
        else None
    )
    if best_snap is None or not (best_snap.archive_sha256 or "").strip():
        failed_reasons.append("missing_golden_rollback_snapshot")

    return (len(failed_reasons) == 0, failed_reasons)


def reap_stale_judge_submissions(
    session: Session,
    space_id: UUID | None = None,
    *,
    dispatch_timeout_seconds: int = 1200,
    submitter_timeout_seconds: int = 180,
) -> dict[str, int]:
    """Requeue stuck dispatched submissions and mark stale submitters offline."""
    now = _utcnow()
    dispatch_cutoff = now - timedelta(seconds=max(1, int(dispatch_timeout_seconds)))
    submitter_cutoff = now - timedelta(seconds=max(1, int(submitter_timeout_seconds)))

    sub_stmt = select(JudgeSubmission).where(
        JudgeSubmission.queue_status == "dispatched",
        JudgeSubmission.dispatched_at.is_not(None),
        JudgeSubmission.dispatched_at < dispatch_cutoff,
    )
    if space_id is not None:
        sub_stmt = sub_stmt.where(JudgeSubmission.space_id == space_id)

    stale_subs = list(session.scalars(sub_stmt.with_for_update(skip_locked=True)).all())
    requeued_count = 0
    for sub in stale_subs:
        prev_submitter_id = str(sub.submitter_id) if sub.submitter_id else None
        sub.queue_status = "queued"
        sub.submitter_id = None
        sub.dispatched_at = None
        requeued_count += 1
        action_zh = _ACTION_ZH.get(sub.action, sub.action)
        emit_activity(
            session,
            space_id=sub.space_id,
            op_slug=sub.op_slug,
            actor_name="提测仲裁",
            kind="judge.submission_requeued",
            severity="warn",
            summary=(
                f"{sub.op_slug} 的{action_zh}任务派发超时（>{dispatch_timeout_seconds}s），"
                "已自动重排入队"
            ),
            payload={
                "submission_row_id": str(sub.id),
                "action": sub.action,
                "target_kind": sub.target_kind,
                "previous_submitter_id": prev_submitter_id,
            },
        )

    submitter_stmt = select(JudgeSubmitter).where(
        JudgeSubmitter.status != "offline",
        JudgeSubmitter.last_heartbeat < submitter_cutoff,
    )
    if space_id is not None:
        submitter_stmt = submitter_stmt.where(JudgeSubmitter.space_id == space_id)

    stale_submitters = list(
        session.scalars(submitter_stmt.with_for_update(skip_locked=True)).all()
    )
    offline_count = 0
    for submitter in stale_submitters:
        submitter.status = "offline"
        offline_count += 1
        kind_zh = "主号" if submitter.kind == "main" else "探针号"
        emit_activity(
            session,
            space_id=submitter.space_id,
            actor_name="提测仲裁",
            kind="judge.submitter_offline",
            severity="warn",
            summary=(
                f"提测端 {submitter.label}（{kind_zh}）心跳超时"
                f"（>{submitter_timeout_seconds}s），已标记离线"
            ),
            payload={
                "submitter_id": str(submitter.id),
                "label": submitter.label,
                "kind": submitter.kind,
            },
        )

    if requeued_count or offline_count:
        session.flush()

    return {
        "requeued_submissions": requeued_count,
        "offline_submitters": offline_count,
    }


def poll_judge_submission(
    session: Session, space_id: UUID, submitter_id: UUID
) -> dict[str, Any] | None:
    """180s-cooldown-enforced dequeue: parallel per-submitter for probe, single-writer for main."""
    submitter = session.scalar(
        select(JudgeSubmitter)
        .where(
            JudgeSubmitter.space_id == space_id,
            JudgeSubmitter.id == submitter_id,
        )
        .with_for_update()
    )
    if submitter is None:
        raise ApiError(
            404,
            "SUBMITTER_NOT_FOUND",
            f"Judge submitter '{submitter_id}' was not found",
        )

    now = _utcnow()
    submitter.last_heartbeat = now
    session.flush()

    reap_stale_judge_submissions(session, space_id)

    # Probe submitters run in parallel (serialized per submitter_id);
    # main submitters enforce space-wide single-writer serialization.
    if submitter.kind == "probe":
        in_flight = session.scalar(
            select(JudgeSubmission.id)
            .where(
                JudgeSubmission.space_id == space_id,
                JudgeSubmission.submitter_id == submitter.id,
                JudgeSubmission.queue_status == "dispatched",
            )
            .limit(1)
        )
    else:
        in_flight = session.scalar(
            select(JudgeSubmission.id)
            .where(
                JudgeSubmission.space_id == space_id,
                JudgeSubmission.target_kind == "main",
                JudgeSubmission.queue_status == "dispatched",
            )
            .limit(1)
        )
    if in_flight is not None:
        session.flush()
        return None

    # 180s cooldown enforcement
    if _cooldown_remaining(submitter, now) > 0:
        submitter.status = "cooldown"
        session.flush()
        return None

    submitter.status = "online"

    action_priority = case(
        (JudgeSubmission.action == "rollback_main", 0),
        (JudgeSubmission.action == "promote_main", 1),
        else_=2,
    )

    while True:
        sub = session.scalar(
            select(JudgeSubmission)
            .where(
                JudgeSubmission.space_id == space_id,
                JudgeSubmission.target_kind == submitter.kind,
                JudgeSubmission.queue_status == "queued",
            )
            .order_by(action_priority.asc(), JudgeSubmission.created_at.asc())
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        if sub is None:
            session.flush()
            return None

        if sub.action == "promote_main" and sub.run_id is not None:
            run = session.get(ExperimentRun, sub.run_id)
            op_state = session.scalar(
                select(OpState).where(
                    OpState.space_id == space_id,
                    OpState.op_slug == sub.op_slug,
                )
            )
            if (
                run is not None
                and op_state is not None
                and run.base_rev != op_state.base_rev
            ):
                sub.queue_status = "canceled"
                sub.error_message = f"Canceled stale promote_main: base_rev {run.base_rev} != {op_state.base_rev}"
                run.decision = "needs_rebase"
                run.next_action = "needs_rebase"
                run.updated_at = now
                session.flush()
                emit_activity(
                    session,
                    space_id=space_id,
                    op_slug=sub.op_slug,
                    actor_name="提测仲裁",
                    kind="judge.promote_canceled_stale",
                    severity="warn",
                    summary=(
                        f"已取消 {sub.op_slug} 过期主号晋升任务"
                        f"（base_rev {run.base_rev} != 当前 {op_state.base_rev}），候选需 Rebase"
                    ),
                    payload={
                        "submission_row_id": str(sub.id),
                        "run_id": str(run.id),
                    },
                )
                continue

        sub.queue_status = "dispatched"
        sub.submitter_id = submitter.id
        sub.dispatched_at = now
        session.flush()

        snap = (
            session.get(OpSnapshot, sub.snapshot_id)
            if sub.snapshot_id is not None
            else None
        )
        op_cfg = session.scalar(
            select(OpConfig).where(
                OpConfig.space_id == space_id,
                OpConfig.op_slug == sub.op_slug,
            )
        )
        from app.platform.compute import resolve_base_tarball_and_patches

        base_info = resolve_base_tarball_and_patches(
            session, space_id, sub.op_slug, snap
        )
        return {
            "submission_row_id": str(sub.id),
            "action": sub.action,
            "target_kind": sub.target_kind,
            "op_slug": sub.op_slug,
            "problem_id": op_cfg.problem_id if op_cfg is not None else None,
            "run_id": str(sub.run_id) if sub.run_id else None,
            "snapshot_id": str(sub.snapshot_id) if sub.snapshot_id else None,
            "snapshot_rev": snap.rev if snap is not None else None,
            "snapshot_sha256": snap.archive_sha256 if snap is not None else "",
            "download_path": f"/api/v1/platform/snapshots/{snap.id}/download"
            if snap is not None
            else None,
            "diff_patch": snap.patch_text if snap is not None else "",
            "attempt_no": sub.attempt_no,
            "total_attempts": sub.total_attempts,
            **base_info,
        }


def _sync_probe_ledger(
    session: Session,
    sub: JudgeSubmission,
    run: ExperimentRun | None,
) -> None:
    from app.platform import probes

    raw_link = (run.pmu_summary_json or {}).get("_probe_link") if run else None
    probe_link = raw_link if isinstance(raw_link, dict) else {}
    linked_pid = None
    if probe_link.get("probe_id"):
        try:
            linked_pid = UUID(str(probe_link["probe_id"]))
        except ValueError:
            pass
    environment = probe_link.get("environment")
    scope = {
        "probe_id": linked_pid,
        "target_signature": str(probe_link.get("target_signature") or "").strip()
        or None,
        "environment": environment if isinstance(environment, dict) else None,
        "actor_name": (run.author_name if run and run.author_name else "探针端"),
    }
    if sub.total_attempts <= 1 or sub.run_id is None:
        if sub.queue_status == "completed":
            probes.record_probe_from_judge(
                session,
                sub.space_id,
                op_slug=sub.op_slug,
                submission_id=sub.submission_id,
                score=sub.score,
                vis_times=sub.vis_times_json,
                est_hid=sub.est_hid,
                hv=sub.hv,
                status=sub.status or "UNKNOWN",
                hypothesis=run.hypothesis if run else "",
                run_id=sub.run_id,
                **scope,
            )
        return

    probes.record_judge_probe_sample(session, sub, **scope)
    batch = list(
        session.scalars(
            select(JudgeSubmission).where(
                JudgeSubmission.space_id == sub.space_id,
                JudgeSubmission.run_id == sub.run_id,
                JudgeSubmission.action == "probe",
                JudgeSubmission.total_attempts == sub.total_attempts,
                JudgeSubmission.queue_status.in_(("completed", "failed", "canceled")),
            )
        )
    )
    if len(batch) < sub.total_attempts:
        return

    scored = [row for row in batch if row.queue_status == "completed"]
    passed = all((row.status or "").strip().lower() == "pass" for row in scored)
    scores = [row.score for row in scored if row.score is not None]
    est_hids = [row.est_hid for row in scored if row.est_hid is not None]
    hvs = [row.hv for row in scored if row.hv is not None]
    probes.record_probe_from_judge(
        session,
        sub.space_id,
        op_slug=sub.op_slug,
        submission_id=None,
        score=statistics.median(scores) if scores else None,
        vis_times=None,
        est_hid=statistics.median(est_hids) if est_hids else None,
        hv=statistics.median(hvs) if hvs else None,
        status="Pass"
        if passed and len(scores) == sub.total_attempts
        else "BATCH_FAILED",
        hypothesis=run.hypothesis if run else "",
        run_id=sub.run_id,
        total_attempts=sub.total_attempts,
        **scope,
    )


def report_judge_submission(
    session: Session,
    space_id: UUID,
    submission_row_id: UUID,
    *,
    submission_id: str | None = None,
    status: str,
    score: float | None = None,
    vis_times: dict[str, Any] | None = None,
    best_times: dict[str, Any] | None = None,
    est_hid: float | None = None,
    hv: float | None = None,
    error_message: str = "",
    daily_used: int | None = None,
    cookie_expires_at: datetime | None = None,
) -> dict[str, Any]:
    """Process a CANNJudge verdict: denoise probes, run correlation/calibration gate, auto-promote, or auto-rollback."""
    sub = session.scalar(
        select(JudgeSubmission)
        .where(
            JudgeSubmission.space_id == space_id,
            JudgeSubmission.id == submission_row_id,
        )
        .with_for_update()
    )
    if sub is None:
        raise ApiError(
            404,
            "SUBMISSION_NOT_FOUND",
            f"JudgeSubmission '{submission_row_id}' was not found",
        )

    # H2.2: Idempotency guard — ignore duplicate/late reports on non-dispatched rows
    if sub.queue_status != "dispatched":
        return {
            "submission_row_id": str(sub.id),
            "action": sub.action,
            "queue_status": sub.queue_status,
            "status": sub.status,
            "score": sub.score,
            "replayed": True,
        }

    now = _utcnow()
    is_dispatch_error = (status or "").strip().upper() in {
        "SUBMIT_ERROR",
        "DISPATCH_ERROR",
        "ERROR",
    }
    sub.queue_status = "failed" if is_dispatch_error else "completed"
    if submission_id is not None:
        sub.submission_id = str(submission_id)[:80]
    sub.status = status[:32]
    sub.score = (
        float(score) if score is not None and math.isfinite(float(score)) else None
    )
    sub.vis_times_json = dict(vis_times or {})
    sub.best_times_json = dict(best_times or {})
    sub.est_hid = (
        float(est_hid)
        if est_hid is not None and math.isfinite(float(est_hid))
        else None
    )
    sub.hv = float(hv) if hv is not None and math.isfinite(float(hv)) else None
    sub.error_message = (error_message or "")[:500]
    sub.reported_at = now

    if sub.submitter_id is not None:
        submitter = session.get(JudgeSubmitter, sub.submitter_id)
        if submitter is not None:
            submitter.last_heartbeat = now
            if not is_dispatch_error:
                submitter.last_submit_at = now
                submitter.status = "cooldown"
                if daily_used is not None:
                    submitter.daily_used = max(0, int(daily_used))
                else:
                    submitter.daily_used = int(submitter.daily_used) + 1
            elif daily_used is not None:
                submitter.daily_used = max(0, int(daily_used))
            if cookie_expires_at is not None:
                submitter.cookie_expires_at = cookie_expires_at
                _check_cookie_expiry_warning(session, space_id, submitter, now=now)

    op_cfg = session.scalar(
        select(OpConfig).where(
            OpConfig.space_id == space_id, OpConfig.op_slug == sub.op_slug
        )
    )
    op_state = session.scalar(
        select(OpState)
        .where(OpState.space_id == space_id, OpState.op_slug == sub.op_slug)
        .with_for_update()
    )
    run = session.get(ExperimentRun, sub.run_id) if sub.run_id is not None else None
    bucket = (
        session.get(OpBucket, run.bucket_id)
        if (run is not None and run.bucket_id is not None)
        else None
    )
    applied_rules = [str(r) for r in (run.applied_rule_ids_json or [])] if run else []

    if sub.action == "probe":
        _sync_probe_ledger(session, sub, run)

    if is_dispatch_error:
        if run is not None:
            run.fail_reason = (error_message or f"Local dispatch error ({sub.status})")[
                :500
            ]
            run.updated_at = now
        action_zh = _ACTION_ZH.get(sub.action, sub.action)
        emit_activity(
            session,
            space_id=space_id,
            op_slug=sub.op_slug,
            actor_name=run.author_name if (run and run.author_name) else "提测仲裁",
            kind="judge.dispatch_error",
            severity="error" if sub.action == "rollback_main" else "warn",
            summary=(
                f"{sub.op_slug} 本地{action_zh}派发异常（{sub.status}）"
                + (f"：{sub.error_message}" if sub.error_message else "")
            ),
            payload={
                "submission_row_id": str(sub.id),
                "action": sub.action,
                "status": sub.status,
                "error_message": sub.error_message,
            },
        )
        # Ensure ExperimentRun never hangs forever in queued_probe / queued_main on terminal dispatch error
        if run is not None:
            if sub.action == "promote_main" and run.decision == "queued_main":
                run.decision = "judge_error"
                run.next_action = "continue"
            elif sub.action == "probe" and run.decision == "queued_probe":
                all_p = list(
                    session.scalars(
                        select(JudgeSubmission).where(
                            JudgeSubmission.space_id == space_id,
                            JudgeSubmission.run_id == run.id,
                            JudgeSubmission.action == "probe",
                        )
                    ).all()
                )
                done_p = [
                    p
                    for p in all_p
                    if p.queue_status in ("completed", "failed", "canceled")
                ]
                exp_total = max((p.total_attempts for p in all_p), default=1)
                if len(done_p) >= exp_total:
                    has_completed = any(p.queue_status == "completed" for p in done_p)
                    if not has_completed:
                        run.decision = "judge_error"
                        run.next_action = "continue"
        session.flush()
        return {
            "submission_row_id": str(sub.id),
            "action": sub.action,
            "queue_status": sub.queue_status,
            "status": sub.status,
            "score": sub.score,
            "run_decision": run.decision if run is not None else None,
            "next_action": run.next_action if run is not None else None,
            "base_rev": op_state.base_rev if op_state is not None else None,
            "main_best_score": op_state.main_best_score
            if op_state is not None
            else None,
            "bench_mode": op_state.bench_mode if op_state is not None else None,
            "rollback_locked": op_cfg.rollback_locked if op_cfg is not None else None,
        }

    from app.platform import workflow as workflow_svc

    if sub.action == "probe" and run is not None and op_state is not None:
        scores_log = list(run.probe_scores_json or [])
        scores_log.append(
            {
                "submission_row_id": str(sub.id),
                "submission_id": sub.submission_id,
                "attempt_no": sub.attempt_no,
                "status": sub.status,
                "score": sub.score,
                "est_hid": sub.est_hid,
                "hv": sub.hv,
                "reported_at": now.isoformat(),
            }
        )
        run.probe_scores_json = scores_log
        run.updated_at = now
        session.flush()

        all_probes = list(
            session.scalars(
                select(JudgeSubmission).where(
                    JudgeSubmission.space_id == space_id,
                    JudgeSubmission.run_id == run.id,
                    JudgeSubmission.action == "probe",
                )
            ).all()
        )
        finished = [
            p
            for p in all_probes
            if p.queue_status in ("completed", "failed", "canceled")
        ]
        expected_total = max((p.total_attempts for p in all_probes), default=1)

        if len(finished) < expected_total:
            score_txt = f"{sub.score:.2f}" if sub.score is not None else "N/A"
            emit_activity(
                session,
                space_id=space_id,
                op_slug=run.op_slug,
                actor_name=run.author_name or "提测仲裁",
                kind="judge.probe_attempt_reported",
                severity="info",
                summary=(
                    f"{run.op_slug} 探针提测进度 {len(finished)}/{expected_total}："
                    f"{sub.status}（得分 {score_txt}）"
                ),
                payload={
                    "run_id": str(run.id),
                    "attempts_done": len(finished),
                    "total_attempts": expected_total,
                    "score": sub.score,
                },
            )
            session.flush()
            return {
                "submission_row_id": str(sub.id),
                "action": "probe",
                "status": sub.status,
                "score": sub.score,
                "run_decision": run.decision,
                "next_action": run.next_action,
                "attempts_done": len(finished),
                "total_attempts": expected_total,
                "base_rev": op_state.base_rev,
                "main_best_score": op_state.main_best_score,
                "bench_mode": op_state.bench_mode,
                "rollback_locked": op_cfg.rollback_locked if op_cfg else False,
            }

        valid_scores = [p.score for p in finished if p.score is not None]
        valid_hids = [p.est_hid for p in finished if p.est_hid is not None]
        valid_hvs = [p.hv for p in finished if p.hv is not None]

        if valid_scores:
            run.probe_median_score = float(statistics.median(valid_scores))
        if valid_hids:
            run.est_hid = float(statistics.median(valid_hids))
        if valid_hvs:
            run.hv = float(statistics.median(valid_hvs))

        prev_hv = op_state.main_best_hv if op_state.main_best_hv > 0.0 else None
        is_ce = detect_counterexample(
            run.local_proxy,
            prev_hv,
            run.hv,
            op_state.est_hid,
            run.est_hid,
        )
        run.is_counterexample = is_ce
        session.flush()

        recent_runs = list(
            session.scalars(
                select(ExperimentRun)
                .where(
                    ExperimentRun.space_id == space_id,
                    ExperimentRun.op_slug == run.op_slug,
                )
                .order_by(ExperimentRun.created_at.desc())
                .limit(30)
            ).all()
        )
        recent_runs.reverse()

        paired_points: list[tuple[float, float]] = []
        ce_flags: list[bool] = []
        for r in recent_runs:
            online_y = r.est_hid if r.est_hid is not None else r.probe_median_score
            if r.local_proxy is not None and online_y is not None:
                paired_points.append((float(r.local_proxy), float(online_y)))
            if (
                r.probe_median_score is not None
                or r.est_hid is not None
                or r.is_counterexample
            ):
                ce_flags.append(bool(r.is_counterexample))

        assessment = assess_correlation(paired_points, ce_flags)
        op_state.corr_rho = assessment.rho
        op_state.corr_tau = assessment.tau
        op_state.counterexample_streak = assessment.consecutive_counterexamples
        op_state.last_new_signal_at = now
        op_state.updated_at = now

        if assessment.needs_calibration:
            ce_runs = [
                {
                    "run_id": str(r.id),
                    "base_rev": r.base_rev,
                    "local_proxy": r.local_proxy,
                    "probe_median_score": r.probe_median_score,
                    "est_hid": r.est_hid,
                    "hv": r.hv,
                    "strategy_tag": r.strategy_tag,
                    "hypothesis": r.hypothesis[:200],
                }
                for r in recent_runs
                if r.is_counterexample
            ][-5:]
            op_state.bench_mode = "CALIBRATE_BENCH"
            op_state.calibration_task_json = build_calibration_task(
                run.op_slug, ce_runs, assessment.rho, assessment.tau
            )
            run.decision = "calibrate_bench"
            run.next_action = "calibrate_bench"
            run.fail_reason = assessment.reason[:500]
            _record_rule_feedback(
                session,
                space_id,
                rule_ids=applied_rules,
                succeeded=False,
                is_counterexample=True,
            )
            if assessment.consecutive_counterexamples >= 2:
                rho_part = (
                    f"，ρ={assessment.rho:.3f}" if assessment.rho is not None else ""
                )
                cal_summary = (
                    f"{run.op_slug} 触发 CALIBRATE_BENCH："
                    f"连续 {assessment.consecutive_counterexamples} 次本地与线上反例{rho_part}，需先校准本地 Bench"
                )
            else:
                rho_part = (
                    f"ρ={assessment.rho:.3f}"
                    if assessment.rho is not None
                    else "ρ 过低"
                )
                cal_summary = (
                    f"{run.op_slug} 触发 CALIBRATE_BENCH："
                    f"本地与线上相关性跌破阈值（{rho_part}），需先校准本地 Bench"
                )
            emit_activity(
                session,
                space_id=space_id,
                op_slug=run.op_slug,
                actor_name="提测仲裁",
                kind="bench.calibration_required",
                severity="error",
                summary=cal_summary,
                payload={
                    "run_id": str(run.id),
                    "rho": assessment.rho,
                    "tau": assessment.tau,
                    "consecutive_counterexamples": assessment.consecutive_counterexamples,
                },
            )
        else:
            approved, failed_reasons = evaluate_auto_promote_main(
                session, space_id, run
            )
            if approved:
                promote_sub = JudgeSubmission(
                    space_id=space_id,
                    op_slug=run.op_slug,
                    run_id=run.id,
                    action="promote_main",
                    target_kind="main",
                    snapshot_id=run.snapshot_id,
                    queue_status="queued",
                    attempt_no=1,
                    total_attempts=1,
                )
                session.add(promote_sub)
                run.decision = "queued_main"
                run.next_action = "continue"
                run.fail_reason = ""
                emit_activity(
                    session,
                    space_id=space_id,
                    op_slug=run.op_slug,
                    actor_name=run.author_name or "提测仲裁",
                    kind="judge.auto_promote_queued",
                    severity="success",
                    summary=(
                        f"{run.op_slug} 探针复测通过（中位分 {run.probe_median_score:.2f}），"
                        "满足 6 项硬条件已自动加入主号晋升队列"
                    ),
                    payload={
                        "run_id": str(run.id),
                        "probe_median_score": run.probe_median_score,
                        "hv": run.hv,
                    },
                )
            elif any(r.startswith("stale_base_rev:") for r in failed_reasons):
                run.decision = "needs_rebase"
                run.next_action = "needs_rebase"
                run.fail_reason = "; ".join(failed_reasons)[:500]
                emit_activity(
                    session,
                    space_id=space_id,
                    op_slug=run.op_slug,
                    actor_name="提测仲裁",
                    kind="run.needs_rebase",
                    severity="warn",
                    summary=f"{run.op_slug} 探针完成后基线版本已更新，候选已标记为需要 Rebase",
                    payload={"run_id": str(run.id), "reasons": failed_reasons},
                )
            elif failed_reasons and set(failed_reasons).issubset(_POLICY_ONLY_BLOCKERS):
                run.decision = "probe_passed_manual"
                run.next_action = "continue"
                run.fail_reason = "; ".join(failed_reasons)[:500]
                blockers_zh = "、".join(
                    _format_probe_reason_zh(r) for r in failed_reasons
                )
                med_txt = (
                    f"{run.probe_median_score:.2f}"
                    if run.probe_median_score is not None
                    else "N/A"
                )
                emit_activity(
                    session,
                    space_id=space_id,
                    op_slug=run.op_slug,
                    actor_name=run.author_name or "提测仲裁",
                    kind="judge.probe_passed_manual",
                    severity="info",
                    summary=(
                        f"{run.op_slug} 探针复测达标（中位分 {med_txt}），"
                        f"暂缓自动晋升（{blockers_zh}）"
                    ),
                    payload={
                        "run_id": str(run.id),
                        "probe_median_score": run.probe_median_score,
                        "blocked_by": failed_reasons,
                    },
                )
            else:
                reason_str = "; ".join(failed_reasons) or f"probe status={sub.status}"
                reason_zh = (
                    "、".join(_format_probe_reason_zh(r) for r in failed_reasons)
                    if failed_reasons
                    else f"探针状态 {sub.status}"
                )
                run.decision = "probe_rejected"
                run.fail_reason = reason_str[:500]
                op_state.no_gain_streak = int(op_state.no_gain_streak) + 1
                run.next_action = workflow_svc.escalate_bucket_on_failure(
                    session,
                    space_id,
                    bucket,
                    op_state,
                    strategy_tag=run.strategy_tag or "unnamed",
                    fail_reason=reason_str,
                )
                _record_rule_feedback(
                    session,
                    space_id,
                    rule_ids=applied_rules,
                    succeeded=False,
                    is_counterexample=bool(run.is_counterexample),
                )
                med_txt = (
                    f"{run.probe_median_score:.2f}"
                    if run.probe_median_score is not None
                    else "N/A"
                )
                emit_activity(
                    session,
                    space_id=space_id,
                    op_slug=run.op_slug,
                    actor_name=run.author_name or "提测仲裁",
                    kind="judge.probe_rejected",
                    severity="warn",
                    summary=(
                        f"{run.op_slug} 探针未达晋升条件（中位分 {med_txt}，"
                        f"连续无收益 {op_state.no_gain_streak} 次）：{reason_zh}"
                    ),
                    payload={
                        "run_id": str(run.id),
                        "reasons": failed_reasons,
                        "no_gain_streak": op_state.no_gain_streak,
                        "next_action": run.next_action,
                    },
                )

    elif sub.action == "promote_main" and op_state is not None:
        prev_main_best = float(op_state.main_best_score)
        if (
            sub.status == "Pass"
            and sub.score is not None
            and sub.score > prev_main_best
        ):
            promoted_snapshot: OpSnapshot | None = None
            if run is not None and run.snapshot_id is not None:
                op_state.best_snapshot_id = run.snapshot_id
                promoted_snapshot = session.get(OpSnapshot, run.snapshot_id)
            elif sub.snapshot_id is not None:
                op_state.best_snapshot_id = sub.snapshot_id
                promoted_snapshot = session.get(OpSnapshot, sub.snapshot_id)

            if promoted_snapshot is not None:
                promoted_snapshot.is_golden = True

            if promoted_snapshot is not None and int(promoted_snapshot.rev) > int(
                op_state.base_rev
            ):
                op_state.base_rev = int(promoted_snapshot.rev)
            else:
                op_state.base_rev = int(op_state.base_rev) + 1

            op_state.main_best_score = float(sub.score)
            if sub.hv is not None:
                op_state.main_best_hv = float(sub.hv)
            elif run is not None and run.hv is not None:
                op_state.main_best_hv = float(run.hv)
            if sub.est_hid is not None:
                op_state.est_hid = float(sub.est_hid)
            elif run is not None and run.est_hid is not None:
                op_state.est_hid = float(run.est_hid)

            op_state.no_gain_streak = 0
            op_state.last_new_signal_at = now
            op_state.updated_at = now
            if op_cfg is not None:
                op_state.estimated_roi = compute_op_roi(
                    main_best_score=op_state.main_best_score,
                    leader_score_clean=op_state.leader_score_clean,
                    target_cutoff=op_state.target_cutoff,
                    difficulty_weight=op_cfg.difficulty_weight,
                    online_rank=op_state.online_rank,
                )

            if bucket is not None:
                bucket.fail_streak = 0
                bucket.updated_at = now
            if run is not None:
                run.decision = "promoted"
                run.next_action = "continue"
                run.fail_reason = ""
                run.updated_at = now

            stale_leases = list(
                session.scalars(
                    select(BucketLease).where(
                        BucketLease.space_id == space_id,
                        BucketLease.op_slug == sub.op_slug,
                        BucketLease.base_rev < op_state.base_rev,
                    )
                ).all()
            )
            emit_activity(
                session,
                space_id=space_id,
                op_slug=sub.op_slug,
                actor_name=run.author_name if (run and run.author_name) else "提测仲裁",
                kind="op.promoted",
                severity="success",
                summary=(
                    f"{sub.op_slug} 主号晋升成功，base_rev 推进至 {op_state.base_rev}"
                    f"（{prev_main_best:.2f} → {op_state.main_best_score:.2f}）"
                ),
                payload={
                    "new_base_rev": op_state.base_rev,
                    "prev_score": prev_main_best,
                    "new_score": op_state.main_best_score,
                    "run_id": str(run.id) if run else None,
                },
            )
            from app.platform import commander as commander_svc

            commander_svc.auto_fulfill_directives(
                session,
                space_id,
                op_slug=sub.op_slug,
                kinds={"REDIRECT", "FORCE_HANDOFF", "REQUEST_PROBE"},
                reason=f"主号晋升刷新最佳分（{prev_main_best:.2f} → {op_state.main_best_score:.2f}）",
                actor_name=run.author_name if (run and run.author_name) else "提测仲裁",
            )
            emit_activity(
                session,
                space_id=space_id,
                op_slug=sub.op_slug,
                actor_name="提测仲裁",
                kind="op.rebase_required",
                severity="warn",
                summary=(
                    f"{sub.op_slug} 基线已更新至 base_rev={op_state.base_rev}，"
                    f"已通知 {len(stale_leases)} 个旧版本在研租约执行 Rebase"
                ),
                payload={
                    "new_base_rev": op_state.base_rev,
                    "affected_leases": [
                        {
                            "bucket_id": str(le.bucket_id),
                            "holder_name": le.holder_name,
                            "old_base_rev": le.base_rev,
                        }
                        for le in stale_leases
                    ],
                },
            )
            _record_rule_feedback(
                session,
                space_id,
                rule_ids=applied_rules,
                succeeded=True,
                is_counterexample=False,
            )
            _trigger_skill_evolution(session, space_id)

        elif sub.status != "Pass" or (
            sub.score is not None
            and sub.score < (prev_main_best - DEFAULT_MAIN_DROP_ROLLBACK)
        ):
            rollback_sub = JudgeSubmission(
                space_id=space_id,
                op_slug=sub.op_slug,
                run_id=sub.run_id,
                action="rollback_main",
                target_kind="main",
                snapshot_id=op_state.best_snapshot_id,
                queue_status="queued",
                attempt_no=1,
                total_attempts=1,
            )
            session.add(rollback_sub)
            if op_cfg is not None:
                op_cfg.rollback_locked = True
                op_cfg.updated_at = now
            if run is not None:
                run.decision = "rolled_back"
                run.next_action = "halt"
                run.fail_reason = (
                    f"Main judge failed/regressed (status={sub.status}, score={sub.score}, "
                    f"prev_best={prev_main_best:.2f}); auto-rollback queued"
                )[:500]
                run.updated_at = now
            _record_rule_feedback(
                session,
                space_id,
                rule_ids=applied_rules,
                succeeded=False,
                is_counterexample=False,
            )
            score_txt = f"{sub.score:.2f}" if sub.score is not None else "N/A"
            trigger_desc = (
                f"主号未 Pass（{sub.status}）"
                if sub.status != "Pass"
                else f"主号掉分超过阈值（{score_txt} vs 历史最高 {prev_main_best:.2f}）"
            )
            emit_activity(
                session,
                space_id=space_id,
                op_slug=sub.op_slug,
                actor_name="提测仲裁",
                kind="judge.auto_rollback_triggered",
                severity="error",
                summary=(
                    f"{sub.op_slug} {trigger_desc}，已自动下发金快照回滚指令并开启保护锁"
                ),
                payload={
                    "submission_row_id": str(sub.id),
                    "rollback_snapshot_id": str(op_state.best_snapshot_id)
                    if op_state.best_snapshot_id
                    else None,
                    "status": sub.status,
                    "score": sub.score,
                    "prev_best": prev_main_best,
                },
            )
        else:
            op_state.no_gain_streak = int(op_state.no_gain_streak) + 1
            op_state.updated_at = now
            if run is not None:
                run.decision = "main_no_gain"
                run.fail_reason = f"Main score {sub.score} did not beat prev_best {prev_main_best:.2f}"
                run.next_action = workflow_svc.escalate_bucket_on_failure(
                    session,
                    space_id,
                    bucket,
                    op_state,
                    strategy_tag=run.strategy_tag or "unnamed",
                    fail_reason=run.fail_reason,
                )
                run.updated_at = now
            score_txt = f"{sub.score:.2f}" if sub.score is not None else "N/A"
            emit_activity(
                session,
                space_id=space_id,
                op_slug=sub.op_slug,
                actor_name=run.author_name if (run and run.author_name) else "提测仲裁",
                kind="judge.main_no_gain",
                severity="warn",
                summary=(
                    f"{sub.op_slug} 主号 Pass 但未创新高"
                    f"（{score_txt} vs 历史最高 {prev_main_best:.2f}）"
                ),
                payload={"score": sub.score, "prev_best": prev_main_best},
            )

    elif sub.action == "rollback_main":
        score_txt = f"{sub.score:.2f}" if sub.score is not None else "N/A"
        emit_activity(
            session,
            space_id=space_id,
            op_slug=sub.op_slug,
            actor_name="提测仲裁",
            kind="judge.rollback_completed",
            severity="info" if sub.status == "Pass" else "error",
            summary=(
                f"{sub.op_slug} 金快照回滚提测已完成（状态 {sub.status}，得分 {score_txt}）"
            ),
            payload={
                "submission_row_id": str(sub.id),
                "submission_id": sub.submission_id,
                "status": sub.status,
                "score": sub.score,
            },
        )

    session.flush()
    return {
        "submission_row_id": str(sub.id),
        "action": sub.action,
        "status": sub.status,
        "score": sub.score,
        "run_decision": run.decision if run is not None else None,
        "next_action": run.next_action if run is not None else None,
        "base_rev": op_state.base_rev if op_state is not None else None,
        "main_best_score": op_state.main_best_score if op_state is not None else None,
        "bench_mode": op_state.bench_mode if op_state is not None else None,
        "rollback_locked": op_cfg.rollback_locked if op_cfg is not None else None,
    }


def report_local_submission(
    session: Session,
    space_id: UUID,
    *,
    op_slug: str,
    actor_name: str,
    target_kind: str = "probe",
    submission_id: str | None = None,
    status: str,
    score: float | None = None,
    vis_times: dict[str, Any] | None = None,
    best_times: dict[str, Any] | None = None,
    est_hid: float | None = None,
    hv: float | None = None,
    run_id: UUID | None = None,
    note: str = "",
) -> dict[str, Any]:
    """Record a locally executed CANNJudge submission and run the full judge state machine loop."""
    if target_kind not in VALID_SUBMITTER_KINDS:
        raise ApiError(
            422,
            "INVALID_TARGET_KIND",
            f"target_kind must be 'main' or 'probe', got '{target_kind}'",
        )
    op_cfg = session.scalar(
        select(OpConfig).where(
            OpConfig.space_id == space_id, OpConfig.op_slug == op_slug
        )
    )
    op_state = session.scalar(
        select(OpState).where(OpState.space_id == space_id, OpState.op_slug == op_slug)
    )
    if op_cfg is None or op_state is None:
        raise ApiError(404, "OP_NOT_FOUND", f"Operator '{op_slug}' was not found")

    run = session.get(ExperimentRun, run_id) if run_id is not None else None
    if run is not None and run.space_id != space_id:
        run = None

    now = _utcnow()
    sub = JudgeSubmission(
        space_id=space_id,
        op_slug=op_slug,
        run_id=run.id if run is not None else None,
        action="promote_main" if target_kind == "main" else "probe",
        target_kind=target_kind,
        snapshot_id=run.snapshot_id if run is not None else None,
        queue_status="dispatched",
        attempt_no=1,
        total_attempts=1,
        dispatched_at=now,
    )
    session.add(sub)
    session.flush()

    report_res = report_judge_submission(
        session,
        space_id,
        sub.id,
        submission_id=submission_id,
        status=status,
        score=score,
        vis_times=vis_times,
        best_times=best_times,
        est_hid=est_hid,
        hv=hv,
    )

    kind_zh = "主号" if target_kind == "main" else "探针"
    score_txt = f"{score:.2f}" if score is not None else "N/A"
    emit_activity(
        session,
        space_id=space_id,
        op_slug=op_slug,
        actor_name=actor_name,
        kind="judge.local_submission_reported",
        severity="success" if status == "Pass" else "warn",
        summary=(
            f"已上报 {op_slug} 本地{kind_zh}提测结果：{status}（得分 {score_txt}）"
            + (f" — {note}" if note else "")
        ),
        payload={
            "submission_row_id": str(sub.id),
            "submission_id": sub.submission_id,
            "target_kind": target_kind,
            "status": status,
            "score": score,
            "note": note,
        },
    )
    session.flush()

    result = _serialize_submission(sub)
    result.update(report_res)
    return result


def trigger_manual_rollback(
    session: Session,
    space_id: UUID,
    *,
    op_slug: str,
    actor_name: str,
    target_snapshot_id: UUID | None = None,
    reason: str = "",
) -> dict[str, Any]:
    """Queue an explicit ``rollback_main`` submission to the golden snapshot and lock auto-promote."""
    op_cfg = session.scalar(
        select(OpConfig).where(
            OpConfig.space_id == space_id, OpConfig.op_slug == op_slug
        )
    )
    op_state = session.scalar(
        select(OpState).where(OpState.space_id == space_id, OpState.op_slug == op_slug)
    )
    if op_cfg is None or op_state is None:
        raise ApiError(404, "OP_NOT_FOUND", f"Operator '{op_slug}' was not found")

    snap_id = target_snapshot_id or op_state.best_snapshot_id
    snap = session.get(OpSnapshot, snap_id) if snap_id is not None else None
    if (
        snap is None
        or snap.space_id != space_id
        or snap.op_slug != op_slug
        or not (snap.archive_sha256 or "").strip()
    ):
        raise ApiError(
            404,
            "SNAPSHOT_NOT_FOUND",
            f"Valid rollback snapshot not found for operator '{op_slug}'",
        )

    sub = JudgeSubmission(
        space_id=space_id,
        op_slug=op_slug,
        action="rollback_main",
        target_kind="main",
        snapshot_id=snap.id,
        queue_status="queued",
        attempt_no=1,
        total_attempts=1,
    )
    session.add(sub)
    op_cfg.rollback_locked = True
    op_cfg.updated_at = _utcnow()
    session.flush()

    emit_activity(
        session,
        space_id=space_id,
        op_slug=op_slug,
        actor_name=actor_name,
        kind="judge.manual_rollback_queued",
        severity="warn",
        summary=(
            f"已手动下发 {op_slug} 回滚指令至 rev {snap.rev} 并开启保护锁"
            + (f"：{reason}" if reason else "")
        ),
        payload={
            "submission_row_id": str(sub.id),
            "snapshot_id": str(snap.id),
            "snapshot_rev": snap.rev,
            "reason": reason,
        },
    )

    return {
        "submission_row_id": str(sub.id),
        "op_slug": op_slug,
        "snapshot_id": str(snap.id),
        "snapshot_rev": snap.rev,
        "rollback_locked": True,
    }


def list_judge_status(
    session: Session,
    space_id: UUID,
    *,
    op_slug: str | None = None,
    limit: int = 30,
) -> dict[str, Any]:
    """Return submitter daemon health, queue counts, and recent judge submissions."""
    now = _utcnow()
    submitters = list(
        session.scalars(
            select(JudgeSubmitter)
            .where(JudgeSubmitter.space_id == space_id)
            .order_by(JudgeSubmitter.kind.asc(), JudgeSubmitter.label.asc())
        ).all()
    )

    sub_stmt = select(JudgeSubmission).where(JudgeSubmission.space_id == space_id)
    if op_slug is not None:
        sub_stmt = sub_stmt.where(JudgeSubmission.op_slug == op_slug)
    capped = max(1, min(int(limit), 200))
    submissions = list(
        session.scalars(
            sub_stmt.order_by(JudgeSubmission.created_at.desc()).limit(capped)
        ).all()
    )

    all_active = list(
        session.scalars(
            select(JudgeSubmission).where(
                JudgeSubmission.space_id == space_id,
                JudgeSubmission.queue_status.in_(("queued", "dispatched")),
            )
        ).all()
    )
    queue_counts = {
        "queued_probe": sum(
            1
            for s in all_active
            if s.target_kind == "probe" and s.queue_status == "queued"
        ),
        "dispatched_probe": sum(
            1
            for s in all_active
            if s.target_kind == "probe" and s.queue_status == "dispatched"
        ),
        "queued_main": sum(
            1
            for s in all_active
            if s.target_kind == "main" and s.queue_status == "queued"
        ),
        "dispatched_main": sum(
            1
            for s in all_active
            if s.target_kind == "main" and s.queue_status == "dispatched"
        ),
    }

    return {
        "submitters": [_serialize_submitter(s, now) for s in submitters],
        "submissions": [_serialize_submission(s) for s in submissions],
        "queue": [_serialize_submission(s) for s in all_active],
        "queue_counts": queue_counts,
    }
