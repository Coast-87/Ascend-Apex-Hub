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

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.platform import material_policy as policy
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
from app.platform.ranking import DEFAULT_CONTEST_OPS, compute_op_roi

COOLDOWN_SECONDS = 180
DEFAULT_MAIN_DROP_ROLLBACK = 1.5
COOKIE_EXPIRY_WARN_HOURS = 48
COOKIE_EXPIRY_WARN_COOLDOWN_HOURS = 6
GREY_ZONE_HALF_WIDTH = 2.5
CLEAR_WIN_SCORE_DELTA = 4.0
CLEAR_WIN_HV_DELTA = 0.03
SIGN_CONFLICT_HV_EPS = 0.005

VALID_SUBMITTER_KINDS = frozenset({"main", "probe"})
VALID_SUBMITTER_STATUS = frozenset({"online", "offline", "cooldown"})
_POLICY_ONLY_BLOCKERS = frozenset(
    {
        "material_review_required",
        "auto_promote_disabled",
        "rollback_locked",
        "main_submitter_quota_or_unavailable",
    }
)


def _resolve_base_reanchor_flag(
    session: Session,
    space_id: UUID,
    op_state: OpState,
    run: ExperimentRun,
    *,
    hv: float | None,
    now: datetime,
    failure_reason: str = "",
) -> None:
    """Update base_hv on valid re-anchor probe, or clear lock with warn on failure to avoid permanent deadlock."""
    dos_re = dict(op_state.dossier_json or {})
    tr_re = dict(dos_re.get("score_tracking") or {})
    tr_re["needs_base_reanchor"] = False
    if hv is not None:
        op_state.main_best_hv = float(hv)
        if run.est_hid is not None:
            op_state.est_hid = float(run.est_hid)
        tr_re["reanchored_at"] = now.isoformat()
        tr_re["reanchored_hv"] = round(float(hv), 4)
        tr_re.pop("reanchor_failed_reason", None)
        dos_re["score_tracking"] = tr_re
        op_state.dossier_json = dos_re
        emit_activity(
            session,
            space_id=space_id,
            op_slug=run.op_slug,
            actor_name="提测仲裁",
            kind="op.base_reanchored",
            severity="success",
            summary=f"{run.op_slug} base_rev 重锚定探针完成，base_hv 更新至 {float(hv):.4f}",
            payload={"run_id": str(run.id), "reanchored_hv": float(hv)},
        )
    else:
        tr_re["reanchor_failed_at"] = now.isoformat()
        tr_re["reanchor_failed_reason"] = (failure_reason or "unknown")[:160]
        dos_re["score_tracking"] = tr_re
        op_state.dossier_json = dos_re
        emit_activity(
            session,
            space_id=space_id,
            op_slug=run.op_slug,
            actor_name="提测仲裁",
            kind="op.base_reanchor_failed",
            severity="warn",
            summary=f"{run.op_slug} base_rev 重锚定失败（{failure_reason}），已解除晋升阻塞避免死锁",
            payload={"run_id": str(run.id), "reason": failure_reason},
        )


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _is_judge_pass(status: str | None) -> bool:
    return (status or "").strip().lower() in {"pass", "accepted"}


def resolve_problem_object_id(
    op_cfg: OpConfig | None, op_slug: str | None = None
) -> str | None:
    """Resolve CANNJudge 24-hex ObjectId from op_cfg or DEFAULT_CONTEST_OPS fallback."""
    if op_cfg is not None:
        prof = (
            op_cfg.bench_profile_json
            if isinstance(op_cfg.bench_profile_json, dict)
            else {}
        )
        oid = str(prof.get("problem_object_id") or "").strip()
        if oid:
            return oid
        slug = op_cfg.op_slug
        pid_str = str(op_cfg.problem_id or "").strip()
    else:
        slug = str(op_slug or "").strip()
        pid_str = ""
    for item in DEFAULT_CONTEST_OPS:
        if item.get("op_slug") == slug or (
            pid_str and str(item.get("problem_id") or "") == pid_str
        ):
            return str(item.get("problem_object_id") or "").strip() or None
    return None


def get_effective_main_anchor(op_state: OpState) -> tuple[float, float]:
    """Return ``(live_main_score, peak_recorded_score)`` for promotion checks (P0-2 / C3)."""
    dossier = op_state.dossier_json if isinstance(op_state.dossier_json, dict) else {}
    tracking = (
        dossier.get("score_tracking")
        if isinstance(dossier.get("score_tracking"), dict)
        else {}
    )
    raw_live = tracking.get("live_main_score")
    raw_peak = tracking.get("peak_recorded_score")
    fallback = float(op_state.main_best_score or 0.0)
    live = (
        float(raw_live)
        if isinstance(raw_live, (int, float))
        and not isinstance(raw_live, bool)
        and math.isfinite(float(raw_live))
        else fallback
    )
    peak = (
        float(raw_peak)
        if isinstance(raw_peak, (int, float))
        and not isinstance(raw_peak, bool)
        and math.isfinite(float(raw_peak))
        else max(fallback, live)
    )
    return live, max(peak, live)


def _update_score_tracking(
    op_state: OpState,
    *,
    live_score: float | None = None,
    peak_score: float | None = None,
    now: datetime | None = None,
) -> None:
    dossier = dict(op_state.dossier_json or {})
    tracking = dict(dossier.get("score_tracking") or {})
    cur_live, cur_peak = get_effective_main_anchor(op_state)
    new_live = float(live_score) if live_score is not None else cur_live
    new_peak = max(
        cur_peak, new_live, float(peak_score) if peak_score is not None else 0.0
    )
    tracking["live_main_score"] = round(new_live, 4)
    tracking["peak_recorded_score"] = round(new_peak, 4)
    if now is not None:
        tracking["updated_at"] = now.isoformat()
    dossier["score_tracking"] = tracking
    op_state.dossier_json = dossier


def _verified_fast_lane_probe_ok(
    session: Session,
    space_id: UUID,
    run: ExperimentRun,
    op_state: OpState,
    op_cfg: OpConfig | None = None,
) -> tuple[bool, Any | None]:
    """Check if run links to a verified >=2-pass probe with matching snapshot SHA256 and dual anchor (C1 + Advantage 4)."""
    from app.platform.models import ProbeRecord

    pmu = run.pmu_summary_json if isinstance(run.pmu_summary_json, dict) else {}
    link = pmu.get("_probe_link") if isinstance(pmu.get("_probe_link"), dict) else {}
    pid_raw = link.get("probe_id")
    if not pid_raw or run.snapshot_id is None:
        return False, None
    try:
        pid = UUID(str(pid_raw))
    except ValueError:
        return False, None
    probe = session.scalar(
        select(ProbeRecord).where(
            ProbeRecord.space_id == space_id,
            ProbeRecord.id == pid,
            ProbeRecord.op_slug == run.op_slug,
        )
    )
    if probe is None or probe.status != "completed" or probe.is_noise_only:
        return False, None
    snap = session.get(OpSnapshot, run.snapshot_id)
    if snap is None or not (snap.archive_sha256 or "").strip():
        return False, None
    p_meta = probe.raw_metrics_json if isinstance(probe.raw_metrics_json, dict) else {}
    p_sha = str(p_meta.get("snapshot_sha256") or "").strip()
    if not p_sha or p_sha != snap.archive_sha256:
        return False, None
    pass_count = int(p_meta.get("pass_count") or 0)
    if pass_count < 2:
        return False, None
    prof = (
        op_cfg.bench_profile_json
        if (op_cfg is not None and isinstance(op_cfg.bench_profile_json, dict))
        else {}
    )
    raw_min_hv = prof.get("min_hv_gain", 0.0)
    min_hv_gain = (
        float(raw_min_hv)
        if isinstance(raw_min_hv, (int, float))
        and not isinstance(raw_min_hv, bool)
        and math.isfinite(float(raw_min_hv))
        else 0.0
    )
    base_hv = float(op_state.main_best_hv or 0.0)
    p_hv = p_meta.get("hv")
    if isinstance(p_hv, (int, float)) and not isinstance(p_hv, bool):
        hv_ok = (
            float(p_hv) >= (base_hv + min_hv_gain)
            if base_hv > 0.0
            else float(p_hv) > 0.0
        )
        return hv_ok, probe
    return False, None


def _is_probe_only_run(run: ExperimentRun | None) -> bool:
    if run is None:
        return False
    pmu = run.pmu_summary_json if isinstance(run.pmu_summary_json, dict) else {}
    return bool(pmu.get("_probe_only")) or str(run.strategy_tag or "").startswith(
        "probe_only"
    )


def _is_strict_isolation(session: Session, op_cfg: OpConfig | None) -> bool:
    from app.platform.probe_isolation import get_probe_isolation_cfg

    return get_probe_isolation_cfg(op_cfg, session=session).block_candidate_to_probe


def _probe_queue_tier(
    session: Session,
    sub: JudgeSubmission,
) -> int:
    """3-tier probe priority: P0 promote/rollback/retest < P1 candidate < P2 X-Ray/probe_only (C2)."""
    if sub.action == "rollback_main":
        return 0
    if sub.action == "promote_main":
        return 1
    if int(sub.attempt_no or 1) >= 2:
        return 2
    if sub.run_id is not None:
        run = session.get(ExperimentRun, sub.run_id)
        if _is_probe_only_run(run):
            return 4
        if run is not None:
            pmu = run.pmu_summary_json if isinstance(run.pmu_summary_json, dict) else {}
            if isinstance(pmu.get("_probe_priority"), int):
                return (
                    2
                    if pmu["_probe_priority"] <= 0
                    else (3 if pmu["_probe_priority"] == 1 else 4)
                )
    return 3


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


def _effective_cooldown_seconds(submitter: JudgeSubmitter) -> int:
    """Resolve per-submitter cooldown seconds (env override supported for multi-probe tuning)."""
    import os as _os

    raw = _os.getenv("APEX_JUDGE_COOLDOWN_SECONDS", "").strip()
    if raw:
        try:
            val = int(raw)
            if 0 <= val <= 3600:
                return val
        except ValueError:
            pass
    return COOLDOWN_SECONDS


def _cooldown_remaining(submitter: JudgeSubmitter, now: datetime) -> int:
    if submitter.last_submit_at is None:
        return 0
    elapsed = (now - submitter.last_submit_at).total_seconds()
    return max(0, int(math.ceil(_effective_cooldown_seconds(submitter) - elapsed)))


def select_best_probe_submitter(
    session: Session,
    space_id: UUID,
    *,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Select the healthiest online probe submitter using least-cooldown / fewest-inflight balancing (C2)."""
    cur = now or _utcnow()
    submitters = list(
        session.scalars(
            select(JudgeSubmitter).where(
                JudgeSubmitter.space_id == space_id,
                JudgeSubmitter.kind == "probe",
                JudgeSubmitter.status.in_(("online", "cooldown")),
                JudgeSubmitter.daily_used < JudgeSubmitter.daily_limit,
            )
        ).all()
    )
    if not submitters:
        return None
    dispatched_counts: dict[UUID, int] = {}
    for sub in session.scalars(
        select(JudgeSubmission).where(
            JudgeSubmission.space_id == space_id,
            JudgeSubmission.target_kind == "probe",
            JudgeSubmission.queue_status == "dispatched",
        )
    ).all():
        if sub.submitter_id is not None:
            dispatched_counts[sub.submitter_id] = (
                dispatched_counts.get(sub.submitter_id, 0) + 1
            )
    submitters.sort(
        key=lambda s: (
            dispatched_counts.get(s.id, 0),
            _cooldown_remaining(s, cur),
            int(s.daily_used or 0),
        )
    )
    best = submitters[0]
    return {
        "submitter_id": str(best.id),
        "label": best.label,
        "cooldown_remaining_sec": _cooldown_remaining(best, cur),
        "in_flight": dispatched_counts.get(best.id, 0),
        "daily_remaining": max(0, int(best.daily_limit) - int(best.daily_used)),
    }


def _append_kb_draft_card(
    session: Session,
    space_id: UUID,
    op_state: OpState,
    run: ExperimentRun | None,
    *,
    outcome: str,
    score: float | None,
    delta_score: float | None,
    hv: float | None,
    delta_hv: float | None,
    reason: str = "",
    now: datetime,
) -> dict[str, Any]:
    """Auto-generate a structured KB draft card after promotion or major rejection (Advantage 2)."""
    from uuid import uuid4 as _uuid4

    draft = {
        "draft_id": f"draft-{str(_uuid4())[:8]}",
        "op_slug": op_state.op_slug,
        "archetype": op_state.archetype,
        "outcome": outcome,
        "strategy_tag": (run.strategy_tag if run else "") or "unnamed",
        "hypothesis": (run.hypothesis[:240] if run and run.hypothesis else ""),
        "run_id": str(run.id) if run is not None else None,
        "score": round(float(score), 4) if score is not None else None,
        "delta_score": round(float(delta_score), 4)
        if delta_score is not None
        else None,
        "hv": round(float(hv), 4) if hv is not None else None,
        "delta_hv": round(float(delta_hv), 4) if delta_hv is not None else None,
        "when_to_apply": (
            f"算子画像 {op_state.archetype}"
            if outcome == "promoted"
            else "仅在存在全新反证或不同 shape 分布时谨慎复验"
        ),
        "when_not_to_apply": (
            ""
            if outcome == "promoted"
            else f"已实证重大驳回/反例（{reason[:120] or outcome}）"
        ),
        "reason": (reason or "")[:300],
        "status": "draft",
        "created_at": now.isoformat(),
    }
    dos = dict(op_state.dossier_json or {})
    drafts = list(dos.get("kb_drafts") or [])
    drafts.insert(0, draft)
    dos["kb_drafts"] = drafts[:20]
    op_state.dossier_json = dos
    # L3 P0-2: dual-write into kb_curation_items while preserving dossier_json["kb_drafts"]
    try:
        from app.platform.kb_curator import enqueue_draft_from_judge

        with session.begin_nested():
            enqueue_draft_from_judge(session, space_id, op_state, run, draft)
    except Exception:
        pass
    emit_activity(
        session,
        space_id=space_id,
        op_slug=op_state.op_slug,
        actor_name="知识蒸馏",
        kind="kb.draft_generated",
        severity="info",
        summary=(
            f"已为 {op_state.op_slug} 自动生成 KB 草稿卡（{outcome} / {draft['strategy_tag']}）"
        ),
        payload={"draft_id": draft["draft_id"], "outcome": outcome},
    )
    return draft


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
    "pending_base_hv_reanchor": "榜首突变，等待 base_rev 重锚定探针完成",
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
        if submitter.kind != kind or submitter.owner_user_id != owner_user_id:
            policy.deny(
                space_id, "register", "SUBMITTER_IDENTITY_MISMATCH", actor=owner_user_id
            )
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
    from app.platform.probe_gate import is_main_diagnostic_run
    from app.platform.probe_isolation import get_probe_isolation_cfg

    if is_main_diagnostic_run(run):
        raise ApiError(
            403,
            "MAIN_DIAGNOSTIC_PROBE_FORBIDDEN",
            "主号诊断运行禁止入队探针号通道。",
        )

    op_cfg = session.scalar(
        select(OpConfig).where(
            OpConfig.space_id == space_id, OpConfig.op_slug == run.op_slug
        )
    )
    iso_cfg = get_probe_isolation_cfg(op_cfg, session=session)
    if iso_cfg.block_candidate_to_probe and not _is_probe_only_run(run):
        raise ApiError(
            403,
            "PROBE_ISOLATION_CANDIDATE_FORBIDDEN",
            f"Operator '{run.op_slug}' has probe_isolation={iso_cfg.mode}: "
            "mainline candidates may not be enqueued to probe submitters; use Main Direct-Lane.",
        )

    if not policy.external(
        space_id,
        "candidate",
        "probe",
        protected=("snapshot",),
        unresolved=() if run.snapshot_id else ("snapshot",),
    ):
        return []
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

    from app.platform.probe_gate import is_main_diagnostic_run

    if is_main_diagnostic_run(run):
        return (False, ["main_diagnostic_isolated_from_promote_main"])

    failed_reasons: list[str] = []

    from app.platform.probe_isolation import get_probe_isolation_cfg

    iso_cfg = get_probe_isolation_cfg(op_cfg, session=session)
    if iso_cfg.block_candidate_to_probe:
        # Strict Main Direct-Lane: candidates never run on probe accounts.
        if not iso_cfg.allow_main_direct_from_local_gate:
            failed_reasons.append("main_direct_disabled")
        pmu = run.pmu_summary_json if isinstance(run.pmu_summary_json, dict) else {}
        eff_proxy = pmu.get("weighted_proxy")
        if not (
            isinstance(eff_proxy, (int, float))
            and not isinstance(eff_proxy, bool)
            and math.isfinite(float(eff_proxy))
        ):
            eff_proxy = run.local_proxy
        if (
            eff_proxy is None
            or not math.isfinite(float(eff_proxy))
            or float(eff_proxy) < 1.01
        ):
            failed_reasons.append(f"insufficient_local_proxy:{eff_proxy}<1.01")
        rho = op_state.corr_rho
        if (
            rho is None
            or not math.isfinite(float(rho))
            or float(rho) < iso_cfg.main_direct_require_rho
        ):
            failed_reasons.append(
                f"insufficient_corr_rho:{rho}<{iso_cfg.main_direct_require_rho:.2f}"
            )
    else:
        # Condition 1: All completed probe submissions for this run have status == "Pass" (>= 1 completed)
        # OR Advantage 4 fast-lane: linked verified 2-pass probe with matching snapshot SHA256 and Δhv > 0.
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
        fast_lane_ok, fast_lane_probe = _verified_fast_lane_probe_ok(
            session, space_id, run, op_state, op_cfg
        )
        if not completed_probes and not fast_lane_ok:
            failed_reasons.append("no_completed_probe_submissions")
        elif completed_probes:
            expected_attempts = max((p.total_attempts for p in probes), default=1)
            if len(completed_probes) < expected_attempts:
                failed_reasons.append(
                    f"incomplete_probe_attempts:{len(completed_probes)}/{expected_attempts}"
                )
            if any(not _is_judge_pass(p.status) for p in completed_probes):
                failed_reasons.append("probe_not_all_pass")

        # Condition 2 (P0-2 + C3 Dual Anchor): probe_median_score > live_main_score + min_gain
        # AND hv >= main_best_hv + min_hv_gain (prevents fake promotion after leader jumps).
        live_main_score, _peak_score = get_effective_main_anchor(op_state)
        prof = (
            op_cfg.bench_profile_json
            if isinstance(op_cfg.bench_profile_json, dict)
            else {}
        )
        raw_min_hv = prof.get("min_hv_gain", 0.0)
        min_hv_gain = (
            float(raw_min_hv)
            if isinstance(raw_min_hv, (int, float))
            and not isinstance(raw_min_hv, bool)
            and math.isfinite(float(raw_min_hv))
            else 0.0
        )
        eff_score = run.probe_median_score
        eff_hv = run.hv
        if fast_lane_ok and fast_lane_probe is not None:
            fp_meta = (
                fast_lane_probe.raw_metrics_json
                if isinstance(fast_lane_probe.raw_metrics_json, dict)
                else {}
            )
            if eff_score is None and fast_lane_probe.score is not None:
                eff_score = float(fast_lane_probe.score)
            if eff_hv is None and isinstance(fp_meta.get("hv"), (int, float)):
                eff_hv = float(fp_meta["hv"])
        if (
            eff_score is None
            or not math.isfinite(eff_score)
            or eff_score <= (live_main_score + op_cfg.min_gain)
        ):
            failed_reasons.append("insufficient_probe_score_gain")
        base_hv = float(op_state.main_best_hv or 0.0)
        paired_meta = (
            (run.pmu_summary_json or {}).get("_paired_baseline")
            if isinstance(run.pmu_summary_json, dict)
            else None
        )
        paired_delta_hv = (
            float(paired_meta["paired_delta_hv"])
            if isinstance(paired_meta, dict)
            and isinstance(paired_meta.get("paired_delta_hv"), (int, float))
            and not isinstance(paired_meta.get("paired_delta_hv"), bool)
            and math.isfinite(float(paired_meta["paired_delta_hv"]))
            else None
        )
        if paired_delta_hv is None and fast_lane_ok and fast_lane_probe is not None:
            fp_meta = (
                fast_lane_probe.raw_metrics_json
                if isinstance(fast_lane_probe.raw_metrics_json, dict)
                else {}
            )
            raw_pd = fp_meta.get("paired_delta_hv")
            if (
                isinstance(raw_pd, (int, float))
                and not isinstance(raw_pd, bool)
                and math.isfinite(float(raw_pd))
            ):
                paired_delta_hv = float(raw_pd)
        if paired_delta_hv is not None:
            if paired_delta_hv < min_hv_gain:
                failed_reasons.append("hv_regression")
        elif base_hv > 0.0 and eff_hv is None:
            failed_reasons.append("hv_missing_for_dual_anchor")
        elif (eff_hv or 0.0) < (base_hv + min_hv_gain):
            failed_reasons.append("hv_regression")

        # C3: Defer auto-promotion while base_rev hv re-anchor is pending after leader jump
        dos_raw = (
            op_state.dossier_json if isinstance(op_state.dossier_json, dict) else {}
        )
        tr_raw = (
            dos_raw.get("score_tracking")
            if isinstance(dos_raw.get("score_tracking"), dict)
            else {}
        )
        if tr_raw.get("needs_base_reanchor") is True:
            failed_reasons.append("pending_base_hv_reanchor")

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
    """Quarantine ambiguous sends and mark stale submitters offline."""
    from app.platform.probe_budget import PENDING

    now = _utcnow()
    dispatch_cutoff = now - timedelta(seconds=max(1, int(dispatch_timeout_seconds)))
    submitter_cutoff = now - timedelta(seconds=max(1, int(submitter_timeout_seconds)))

    sub_stmt = select(JudgeSubmission).where(
        JudgeSubmission.queue_status == "dispatched",
        JudgeSubmission.dispatched_at.is_not(None),
        JudgeSubmission.dispatched_at < dispatch_cutoff,
        JudgeSubmission.status.is_distinct_from(PENDING),
    )
    if space_id is not None:
        sub_stmt = sub_stmt.where(JudgeSubmission.space_id == space_id)

    stale_subs = list(session.scalars(sub_stmt.with_for_update(skip_locked=True)).all())
    requeued_count = 0
    for sub in stale_subs:
        prev_submitter_id = str(sub.submitter_id) if sub.submitter_id else None
        sub.status = PENDING
        action_zh = _ACTION_ZH.get(sub.action, sub.action)
        emit_activity(
            session,
            space_id=sub.space_id,
            op_slug=sub.op_slug,
            actor_name="提测仲裁",
            kind="judge.submission_uncertain",
            severity="warn",
            summary=(
                f"{sub.op_slug} 的{action_zh}任务派发超时（>{dispatch_timeout_seconds}s），"
                "发送状态未知，保留原任务等待回执或核对未发证明"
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

    if stale_subs or offline_count:
        session.flush()

    return {
        "requeued_submissions": requeued_count,
        "uncertain_submissions": len(stale_subs),
        "offline_submitters": offline_count,
    }


def _load_snapshot_source_files(
    session: Session,
    space_id: UUID,
    op_slug: str,
    snap: OpSnapshot | None,
    *,
    strict_probe_target: bool = False,
) -> tuple[dict[str, str], str]:
    """Materialize source files for similarity checks, falling back to patch added lines."""
    if snap is None:
        return {}, ""
    from app.platform.compute import _is_tarball_path, resolve_base_tarball_and_patches
    from app.platform.probe_isolation import extract_added_files_from_patch
    from app.platform.source_materialize import (
        fetch_materialization_meta,
        materialize_source_from_meta,
    )

    mat_err = ""
    try:
        meta = fetch_materialization_meta(
            session, space_id, op_slug, snap, strict=strict_probe_target
        )
        if meta:
            mat = materialize_source_from_meta(
                meta, use_cache=False, verify_base=strict_probe_target
            )
            if mat.materialized and mat.file_sources:
                return mat.file_sources, ""
            mat_err = mat.error or "materialization_empty"
    except Exception as exc:
        mat_err = f"materialization_exception:{type(exc).__name__}"

    if strict_probe_target:
        return {}, mat_err or (
            "probe_tarball_unreadable"
            if _is_tarball_path(snap.archive_path)
            else "missing_materialization_base"
        )

    chain_info = resolve_base_tarball_and_patches(session, space_id, op_slug, snap)
    merged: dict[str, str] = {}
    for p_text in chain_info.get("patch_chain") or []:
        for path, body in extract_added_files_from_patch(str(p_text)).items():
            merged[path] = f"{merged[path]}\n{body}" if path in merged else body
    if snap.patch_text and not merged:
        merged = extract_added_files_from_patch(snap.patch_text)
    return merged, ""


def _enforce_probe_dispatch_gate(
    session: Session,
    space_id: UUID,
    sub: JudgeSubmission,
    op_cfg: OpConfig | None,
    op_state: OpState | None,
    now: datetime,
    *,
    submitter_id: UUID | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Final non-bypassable dispatch gate for target_kind='probe' submissions."""
    from app.platform.probe_gate import (
        _load_main_files,
        is_main_diagnostic_run,
        record_dispatch_gate_audit,
    )
    from app.platform.probe_isolation import (
        get_probe_isolation_cfg,
        is_probe_shell_lineage,
        scan_probe_similarity,
    )

    run = session.get(ExperimentRun, sub.run_id) if sub.run_id is not None else None
    if is_main_diagnostic_run(run):
        sub.queue_status = "canceled"
        sub.error_message = (
            "PROBE_LINEAGE_VIOLATION: main_diagnostic_forbidden_on_probe_channel"
        )
        if run is not None:
            run.decision = "canceled"
            run.fail_reason = sub.error_message
            run.updated_at = now
        session.flush()
        record_dispatch_gate_audit(
            session,
            space_id=space_id,
            actor_id=submitter_id or sub.submitter_id or sub.id,
            op_slug=sub.op_slug,
            submission_row_id=sub.id,
            snapshot_id=sub.snapshot_id,
            allowed=False,
            code="PROBE_LINEAGE_VIOLATION",
            details={"reason": "main_diagnostic_forbidden_on_probe_channel"},
        )
        return False, {}

    iso_cfg = get_probe_isolation_cfg(op_cfg, session=session)
    if not iso_cfg.is_strict:
        return True, {}

    snap = (
        session.get(OpSnapshot, sub.snapshot_id)
        if sub.snapshot_id is not None
        else None
    )

    # Hard Gate A: action, run type, non-diagnostic, non-golden, non-best, strict probe_shell lineage
    lineage_violations: list[str] = []
    if sub.action != "probe":
        lineage_violations.append(f"invalid_action:{sub.action}")
    if is_main_diagnostic_run(run):
        lineage_violations.append("main_diagnostic_forbidden_on_probe_channel")
    if not _is_probe_only_run(run):
        lineage_violations.append("not_probe_only_run")
    if snap is None:
        lineage_violations.append("snapshot_missing")
    else:
        if bool(getattr(snap, "is_golden", False)):
            lineage_violations.append("snapshot_is_golden")
        if op_state is not None and op_state.best_snapshot_id == snap.id:
            lineage_violations.append("snapshot_is_best_snapshot")
        ok_lineage, lineage_reason = is_probe_shell_lineage(
            session,
            space_id,
            sub.op_slug,
            snap,
            iso_cfg.probe_shell_rev,
            op_state=op_state,
        )
        if not ok_lineage:
            lineage_violations.append(lineage_reason)

    if lineage_violations:
        reason_str = "; ".join(lineage_violations)
        sub.queue_status = "canceled"
        sub.error_message = f"PROBE_LINEAGE_VIOLATION: {reason_str}"[:500]
        if run is not None:
            run.decision = "canceled"
            run.fail_reason = sub.error_message
            run.updated_at = now
        session.flush()
        emit_activity(
            session,
            space_id=space_id,
            op_slug=sub.op_slug,
            actor_name="探针隔离终闸",
            kind="judge.probe_leak_blocked",
            severity="error",
            summary=f"已拦截 {sub.op_slug} 探针血统违规提交（{reason_str}）",
            payload={
                "code": "PROBE_LINEAGE_VIOLATION",
                "submission_row_id": str(sub.id),
                "run_id": str(run.id) if run is not None else None,
                "snapshot_id": str(sub.snapshot_id) if sub.snapshot_id else None,
                "violations": lineage_violations,
            },
        )
        record_dispatch_gate_audit(
            session,
            space_id=space_id,
            actor_id=submitter_id or sub.submitter_id or sub.id,
            op_slug=sub.op_slug,
            submission_row_id=sub.id,
            snapshot_id=sub.snapshot_id,
            allowed=False,
            code="PROBE_LINEAGE_VIOLATION",
            details={"reason": reason_str},
        )
        return False, {}

    # Hard Gate B: materialized source k-gram containment + contiguous line scan
    probe_files, probe_mat_err = _load_snapshot_source_files(
        session, space_id, sub.op_slug, snap, strict_probe_target=True
    )
    if probe_mat_err:
        sub.queue_status = "canceled"
        sub.error_message = f"PROBE_SIMILARITY_SCAN_ERROR: {probe_mat_err}"[:500]
        if run is not None:
            run.decision = "canceled"
            run.fail_reason = sub.error_message
            run.updated_at = now
        session.flush()
        emit_activity(
            session,
            space_id=space_id,
            op_slug=sub.op_slug,
            actor_name="探针隔离终闸",
            kind="judge.probe_leak_blocked",
            severity="error",
            summary=f"已拦截 {sub.op_slug} 探针源码物化失败（{probe_mat_err}），拒绝盲发",
            payload={
                "code": "PROBE_SIMILARITY_SCAN_ERROR",
                "submission_row_id": str(sub.id),
                "run_id": str(run.id) if run is not None else None,
                "snapshot_id": str(sub.snapshot_id) if sub.snapshot_id else None,
                "error": probe_mat_err,
            },
        )
        record_dispatch_gate_audit(
            session,
            space_id=space_id,
            actor_id=submitter_id or sub.submitter_id or sub.id,
            op_slug=sub.op_slug,
            submission_row_id=sub.id,
            snapshot_id=sub.snapshot_id,
            allowed=False,
            code="PROBE_SIMILARITY_SCAN_ERROR",
            details={"error": probe_mat_err},
        )
        return False, {}

    # Hard Gate A2: verify non-symlink .probe-shell-only marker directly on base tarball
    from app.platform.probe_isolation import inspect_tarball_has_probe_marker
    from app.platform.snapshots import SnapshotStore
    from app.platform.source_materialize import fetch_materialization_meta

    mat_meta = fetch_materialization_meta(
        session, space_id, sub.op_slug, snap, strict=True
    )
    base_arc = str(mat_meta.get("base_archive_path") or "") if mat_meta else ""
    base_sha = (str(mat_meta.get("base_sha256") or "") or None) if mat_meta else None
    marker_ok = False
    if base_arc:
        try:
            raw_base = SnapshotStore().read_snapshot(base_arc, expected_sha256=base_sha)
            marker_ok = inspect_tarball_has_probe_marker(raw_base)
        except Exception:
            marker_ok = False
    if not marker_ok:
        sub.queue_status = "canceled"
        sub.error_message = "PROBE_LINEAGE_VIOLATION: missing_probe_marker"
        if run is not None:
            run.decision = "canceled"
            run.fail_reason = sub.error_message
            run.updated_at = now
        session.flush()
        emit_activity(
            session,
            space_id=space_id,
            op_slug=sub.op_slug,
            actor_name="探针隔离终闸",
            kind="judge.probe_leak_blocked",
            severity="error",
            summary=f"已拦截 {sub.op_slug} 缺失非符号链接 .probe-shell-only 标记的探针提交",
            payload={
                "code": "PROBE_LINEAGE_VIOLATION",
                "submission_row_id": str(sub.id),
                "run_id": str(run.id) if run is not None else None,
                "snapshot_id": str(sub.snapshot_id) if sub.snapshot_id else None,
                "violations": ["missing_probe_marker"],
            },
        )
        record_dispatch_gate_audit(
            session,
            space_id=space_id,
            actor_id=submitter_id or sub.submitter_id or sub.id,
            op_slug=sub.op_slug,
            submission_row_id=sub.id,
            snapshot_id=sub.snapshot_id,
            allowed=False,
            code="PROBE_LINEAGE_VIOLATION",
            details={"reason": "missing_probe_marker"},
        )
        return False, {}
    common_snap: OpSnapshot | None = None
    if iso_cfg.probe_shell_rev is not None:
        common_snap = session.scalar(
            select(OpSnapshot).where(
                OpSnapshot.space_id == space_id,
                OpSnapshot.op_slug == sub.op_slug,
                OpSnapshot.rev == int(iso_cfg.probe_shell_rev),
            )
        )
    common_files, common_mat_err = (
        _load_snapshot_source_files(session, space_id, sub.op_slug, common_snap)
        if (common_snap is not None and snap is not None and common_snap.id != snap.id)
        else ({}, "")
    )
    if common_mat_err:
        # Fail more conservatively: do not subtract an unreadable scaffold snapshot.
        common_files = {}

    main_files_list, main_error = _load_main_files(
        session, space_id, sub.op_slug, op_state, dispatch_snapshot_id=snap.id
    )
    if main_error:
        sub.queue_status = "canceled"
        sub.error_message = f"PROBE_SIMILARITY_SCAN_ERROR: {main_error}"
        if run is not None:
            run.decision = "canceled"
            run.fail_reason = sub.error_message
            run.updated_at = now
        session.flush()
        record_dispatch_gate_audit(
            session,
            space_id=space_id,
            actor_id=submitter_id or sub.submitter_id or sub.id,
            op_slug=sub.op_slug,
            submission_row_id=sub.id,
            snapshot_id=sub.snapshot_id,
            allowed=False,
            code="PROBE_SIMILARITY_SCAN_ERROR",
            details={"error": main_error},
        )
        return False, {}

    sim = scan_probe_similarity(
        probe_files,
        main_files_list,
        common_files=common_files,
        max_containment=iso_cfg.max_code_containment,
        max_contiguous_lines=iso_cfg.max_contiguous_shared_lines,
        whitelist=iso_cfg.scaffold_whitelist_paths,
    )
    if sim["blocked"]:
        detail = (
            f"matched={sim['matched_ref']} {sim['reason']} "
            f"files={','.join(sim['matched_files'][:3])}"
        ).strip()
        sub.queue_status = "canceled"
        sub.error_message = f"PROBE_SIMILARITY_BLOCKED: {detail}"[:500]
        if run is not None:
            run.decision = "canceled"
            run.fail_reason = sub.error_message
            run.updated_at = now
        session.flush()
        emit_activity(
            session,
            space_id=space_id,
            op_slug=sub.op_slug,
            actor_name="探针隔离终闸",
            kind="judge.probe_leak_blocked",
            severity="error",
            summary=f"已拦截 {sub.op_slug} 高雷同度探针提交（{detail}）",
            payload={
                "code": "PROBE_SIMILARITY_BLOCKED",
                "submission_row_id": str(sub.id),
                "run_id": str(run.id) if run is not None else None,
                "snapshot_id": str(sub.snapshot_id) if sub.snapshot_id else None,
                **sim,
            },
        )
        record_dispatch_gate_audit(
            session,
            space_id=space_id,
            actor_id=submitter_id or sub.submitter_id or sub.id,
            op_slug=sub.op_slug,
            submission_row_id=sub.id,
            snapshot_id=sub.snapshot_id,
            allowed=False,
            code="PROBE_SIMILARITY_BLOCKED",
            details=sim,
        )
        return False, {}

    record_dispatch_gate_audit(
        session,
        space_id=space_id,
        actor_id=submitter_id or sub.submitter_id or sub.id,
        op_slug=sub.op_slug,
        submission_row_id=sub.id,
        snapshot_id=sub.snapshot_id,
        allowed=True,
        code="ALLOW_PROBE_B",
        details={"probe_shell_rev": iso_cfg.probe_shell_rev},
    )
    return True, {
        "snapshot_track": "probe_shell",
        "probe_gate_verified": True,
        "probe_shell_rev": iso_cfg.probe_shell_rev,
    }


def poll_judge_submission(
    session: Session, space_id: UUID, submitter_id: UUID, *, principal=None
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

    # C2 SQL-level 3-tier priority (avoids LIMIT starvation & N+1 run lookups):
    # 0=rollback_main, 1=promote_main, 2=base_reanchor or grey-zone retest (no queued attempt_no=1 left),
    # 3=candidate probe, 4=probe_only/X-Ray
    from sqlalchemy.orm import aliased

    sibling_attempt1 = aliased(JudgeSubmission)
    has_queued_attempt1 = (
        select(sibling_attempt1.id)
        .where(
            sibling_attempt1.space_id == JudgeSubmission.space_id,
            sibling_attempt1.run_id == JudgeSubmission.run_id,
            sibling_attempt1.action == "probe",
            sibling_attempt1.queue_status == "queued",
            sibling_attempt1.attempt_no == 1,
        )
        .exists()
    )
    tier_expr = case(
        (JudgeSubmission.action == "rollback_main", 0),
        (JudgeSubmission.action == "promote_main", 1),
        (ExperimentRun.strategy_tag == "probe_only:base_reanchor", 2),
        (
            (JudgeSubmission.attempt_no >= 2)
            & JudgeSubmission.run_id.is_not(None)
            & ~has_queued_attempt1,
            2,
        ),
        (ExperimentRun.strategy_tag.like("probe_only%"), 4),
        else_=3,
    )

    # Never select the same blocked row repeatedly in this transaction.
    skipped_ops: set[str] = set()
    skipped_rows: set[UUID] = set()
    while True:
        ordered_ids = list(
            session.scalars(
                select(JudgeSubmission.id)
                .outerjoin(ExperimentRun, JudgeSubmission.run_id == ExperimentRun.id)
                .where(
                    JudgeSubmission.space_id == space_id,
                    JudgeSubmission.target_kind == submitter.kind,
                    JudgeSubmission.queue_status == "queued",
                    JudgeSubmission.op_slug.notin_(skipped_ops),
                    JudgeSubmission.id.notin_(skipped_rows),
                )
                .order_by(
                    tier_expr.asc(),
                    JudgeSubmission.created_at.asc(),
                    JudgeSubmission.attempt_no.asc(),
                )
                .limit(64)
            ).all()
        )
        sub: JudgeSubmission | None = None
        for cand_id in ordered_ids:
            sub = session.scalar(
                select(JudgeSubmission)
                .where(
                    JudgeSubmission.id == cand_id,
                    JudgeSubmission.queue_status == "queued",
                )
                .with_for_update(skip_locked=True)
            )
            if sub is not None:
                break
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

        from app.platform.probe_budget import reserve_dispatch

        # Recheck H10 external policy BEFORE materializing or mutating queued rows.
        if not policy.external(
            space_id,
            "pickup",
            sub.action,
            protected=("snapshot",) if sub.snapshot_id else (),
            unresolved=() if sub.snapshot_id else ("snapshot",),
            actor=submitter.id,
        ):
            if not sub.snapshot_id:
                # Older rows can outlive a deleted snapshot (ON DELETE SET NULL).
                skipped_rows.add(sub.id)
                continue
            return None

        probe_gate_meta: dict[str, Any] = {}
        if submitter.kind == "probe" or sub.target_kind == "probe":
            gate_cfg = session.scalar(
                select(OpConfig).where(
                    OpConfig.space_id == space_id,
                    OpConfig.op_slug == sub.op_slug,
                )
            )
            gate_state = session.scalar(
                select(OpState).where(
                    OpState.space_id == space_id,
                    OpState.op_slug == sub.op_slug,
                )
            )
            allowed, probe_gate_meta = _enforce_probe_dispatch_gate(
                session,
                space_id,
                sub,
                gate_cfg,
                gate_state,
                now,
                submitter_id=submitter.id,
            )
            if not allowed:
                continue

        from app.platform.judge_channels import dispatch_key

        try:
            key = dispatch_key(
                session,
                principal,
                submitter,
                sub,
                probe_verified=probe_gate_meta.get("probe_gate_verified") is True,
            )
        except ApiError as exc:
            if exc.code == "DAILY_LIMIT_REACHED":
                return None
            # A stale row must not terminate the polling process or block valid jobs.
            # Keep the audited row for review, never suppress authorization failures.
            if exc.code not in {
                "PROMOTION_BLOCKED",
                "PROBE_ISOLATION_REQUIRED",
                "INCOMPLETE_MATERIAL",
                "LOCAL_PURPOSE_MISMATCH",
                "STALE_PROMOTION",
            }:
                raise
            skipped_rows.add(sub.id)
            continue
        decision = reserve_dispatch(
            session,
            sub,
            submitter,
            now,
            execution_key=key,
            actor=principal.agent_id if key else None,
        )
        if decision == "skip_operator":
            skipped_ops.add(sub.op_slug)
            continue
        if decision == "skip_row":
            skipped_rows.add(sub.id)
            continue
        if decision != "reserved":
            return None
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
            session, space_id, sub.op_slug, snap, strict_lineage=True
        )
        base_info.pop("patch_archives", None)
        artifact_path = f"/api/v1/judge/submissions/{sub.id}/material"
        if base_info.get("base_snapshot_id"):
            base_info["base_snapshot_url"] = (
                f"{artifact_path}/{base_info['base_snapshot_id']}"
            )
        problem_object_id = resolve_problem_object_id(op_cfg, sub.op_slug)
        return {
            "submission_row_id": str(sub.id),
            "action": sub.action,
            "target_kind": sub.target_kind,
            "op_slug": sub.op_slug,
            "problem_id": op_cfg.problem_id if op_cfg is not None else None,
            "problem_object_id": problem_object_id,
            "run_id": str(sub.run_id) if sub.run_id else None,
            "snapshot_id": str(sub.snapshot_id) if sub.snapshot_id else None,
            "snapshot_rev": snap.rev if snap is not None else None,
            "snapshot_sha256": snap.archive_sha256 if snap is not None else "",
            "download_path": f"{artifact_path}/{snap.id}" if snap is not None else None,
            "diff_patch": snap.patch_text if snap is not None else "",
            "attempt_no": sub.attempt_no,
            "total_attempts": sub.total_attempts,
            **probe_gate_meta,
            **base_info,
        }


def _compute_vis_score(
    vis_times: dict[str, Any] | None, best_times: dict[str, Any] | None
) -> float | None:
    """Compute visible testcase mean speedup score (0..100+) for node speed classification."""
    if not isinstance(vis_times, dict) or not isinstance(best_times, dict):
        return None
    ratios: list[float] = []
    for k, tv in vis_times.items():
        bv = best_times.get(k)
        if (
            isinstance(tv, (int, float))
            and not isinstance(tv, bool)
            and isinstance(bv, (int, float))
            and not isinstance(bv, bool)
            and float(tv) > 0.0
            and float(bv) > 0.0
            and math.isfinite(float(tv))
            and math.isfinite(float(bv))
        ):
            ratios.append(float(bv) / float(tv))
    if not ratios:
        return None
    return round((sum(ratios) / len(ratios)) * 100.0, 4)


def _sync_probe_ledger(
    session: Session,
    sub: JudgeSubmission,
    run: ExperimentRun | None,
    *,
    vis_score: float | None = None,
) -> None:
    from app.platform import probes

    effective_vis_score = (
        float(vis_score)
        if vis_score is not None and math.isfinite(float(vis_score))
        else _compute_vis_score(sub.vis_times_json, sub.best_times_json)
    )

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
                vis_score=effective_vis_score,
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
    passed = all(_is_judge_pass(row.status) for row in scored)
    scores = [row.score for row in scored if row.score is not None]
    pass_count = sum(
        1 for row in scored if _is_judge_pass(row.status) and row.score is not None
    )
    est_hids = [row.est_hid for row in scored if row.est_hid is not None]
    hvs = [row.hv for row in scored if row.hv is not None]
    vis_scores = [
        vs
        for vs in (
            _compute_vis_score(row.vis_times_json, row.best_times_json)
            for row in scored
        )
        if vs is not None
    ]
    if not vis_scores and effective_vis_score is not None:
        vis_scores = [effective_vis_score]
    probes.record_probe_from_judge(
        session,
        sub.space_id,
        op_slug=sub.op_slug,
        submission_id=None,
        score=statistics.median(scores) if scores else None,
        vis_times=None,
        est_hid=statistics.median(est_hids) if est_hids else None,
        hv=statistics.median(hvs) if hvs else None,
        vis_score=statistics.median(vis_scores) if vis_scores else None,
        status="Pass"
        if passed and len(scores) == sub.total_attempts
        else "BATCH_FAILED",
        hypothesis=run.hypothesis if run else "",
        run_id=sub.run_id,
        total_attempts=sub.total_attempts,
        pass_count=pass_count,
        **scope,
    )


def _receipt_id(
    session: Session, space_id: UUID, value: str | None, *, exclude: UUID | None = None
) -> str | None:
    cleaned = (value or "").strip()
    if len(cleaned) > 80:
        raise ApiError(422, "INVALID_SUBMISSION_ID", "来源回执不能超过 80 个字符")
    if not cleaned:
        return None
    # Older clients could persist surrounding whitespace. New rows always use
    # the normalized id and the existing unique index handles concurrent writers.
    query = select(JudgeSubmission.id).where(
        JudgeSubmission.space_id == space_id,
        func.btrim(JudgeSubmission.submission_id, " \t\n\r\v\f") == cleaned,
    )
    if exclude is not None:
        query = query.where(JudgeSubmission.id != exclude)
    if session.scalar(query):
        raise ApiError(409, "RECEIPT_ALREADY_BOUND", "来源回执已记录")
    return cleaned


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
    vis_score: float | None = None,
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

    from app.platform.probe_gate import is_main_diagnostic_run

    _sub_run = session.get(ExperimentRun, sub.run_id) if sub.run_id else None
    if (sub.action == "probe") != (sub.target_kind == "probe") or (
        sub.action == "promote_main"
        and _sub_run is not None
        and (_is_probe_only_run(_sub_run) or is_main_diagnostic_run(_sub_run))
    ):
        policy.deny(space_id, "report", "LOCAL_PURPOSE_MISMATCH", category="A")
    if sub.target_kind == "main":
        from app.platform.models import ProbeAttempt

        attempt = session.get(ProbeAttempt, sub.id)
        sender = (
            session.get(JudgeSubmitter, sub.submitter_id) if sub.submitter_id else None
        )
        source_run = session.get(ExperimentRun, sub.run_id) if sub.run_id else None
        if (
            not sub.snapshot_id
            or not sub.dispatched_at
            or not sender
            or sender.kind != "main"
            or sender.space_id != space_id
            or not attempt
            or attempt.origin != "judge"
            or attempt.state != "uncertain"
            or attempt.actor_id != sender.id
            or attempt.account_ref != str(sender.id)
            or attempt.space_id != space_id
            or attempt.request_id != str(sub.id)
            or attempt.op_slug != sub.op_slug
            or attempt.task_id != (sub.run_id or sub.id)
            or (
                sub.action == "promote_main"
                and (
                    not source_run
                    or source_run.snapshot_id != sub.snapshot_id
                    or source_run.space_id != space_id
                    or source_run.op_slug != sub.op_slug
                )
            )
        ):
            policy.deny(space_id, "report", "MISSING_DISPATCH", category="A")
    now = _utcnow()
    is_dispatch_error = (status or "").strip().upper() in {
        "SUBMIT_ERROR",
        "DISPATCH_ERROR",
        "ERROR",
    }
    from app.platform.probe_budget import PENDING, settle_dispatch

    submission_id = _receipt_id(session, space_id, submission_id, exclude=sub.id)
    from app.platform.judge_channels import require_send_receipt

    if sub.submission_id and sub.submission_id.strip() != submission_id:
        raise ApiError(409, "RECEIPT_MISMATCH", "在途回执编号不一致")
    uncertain = is_dispatch_error and not submission_id
    if not uncertain and require_send_receipt(session, sub, submission_id):
        # Unknown or interim executor responses cannot unlock main or trigger rollback.
        uncertain = status.strip().casefold() not in {
            "pass",
            "accepted",
            "fail",
            "failed",
            "wrong answer",
            "compile error",
            "runtime error",
            "error",
            "time limit exceeded",
            "memory limit exceeded",
            "system error",
            "rejected",
        }
    if uncertain:
        if submission_id:
            sub.submission_id = submission_id
        # A transport error cannot tell whether the remote action happened.
        sub.status = PENDING
        session.flush()
        return {
            "submission_row_id": str(sub.id),
            "action": sub.action,
            "queue_status": sub.queue_status,
            "status": sub.status,
            "score": None,
            "replayed": False,
        }
    sub.queue_status = "failed" if is_dispatch_error else "completed"
    if submission_id is not None:
        sub.submission_id = submission_id
    settle_dispatch(session, sub, now)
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

    if sub.action == "probe" and not (
        run is not None
        and str(run.strategy_tag or "")
        in {"probe_only:paired_baseline", "probe_only:base_reanchor"}
    ):
        _sync_probe_ledger(session, sub, run, vis_score=vis_score)
    effective_sub_vis_score = (
        float(vis_score)
        if vis_score is not None and math.isfinite(float(vis_score))
        else _compute_vis_score(sub.vis_times_json, sub.best_times_json)
    )

    if is_dispatch_error:
        # Round-2 fix HIGH #2: clear needs_base_reanchor if base_reanchor fails dispatch so promote is not deadlocked
        if (
            sub.action == "probe"
            and run is not None
            and op_state is not None
            and str(run.strategy_tag or "").startswith("probe_only:base_reanchor")
        ):
            _resolve_base_reanchor_flag(
                session,
                space_id,
                op_state,
                run,
                hv=None,
                now=now,
                failure_reason=f"dispatch_error:{sub.status}",
            )
        # MEDIUM #11: Unblock reserved ProbeRecord immediately on dispatch error
        if sub.action == "probe" and run is not None:
            from app.platform.models import ProbeRecord

            raw_link = (run.pmu_summary_json or {}).get("_probe_link")
            pid_raw = raw_link.get("probe_id") if isinstance(raw_link, dict) else None
            if pid_raw:
                try:
                    p_row = session.scalar(
                        select(ProbeRecord).where(
                            ProbeRecord.space_id == space_id,
                            ProbeRecord.id == UUID(str(pid_raw)),
                            ProbeRecord.status.in_(("reserved", "running")),
                        )
                    )
                    if p_row is not None:
                        p_row.status = "failed"
                        p_row.conclusion = (
                            f"派发异常（{sub.status}）：{sub.error_message}"
                        )[:600]
                        p_row.updated_at = now
                except ValueError:
                    pass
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
                            JudgeSubmission.error_message != "UNVERIFIED_LOCAL_RECEIPT",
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
                    JudgeSubmission.error_message != "UNVERIFIED_LOCAL_RECEIPT",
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

        # P2-1: Parse/tool error isolation — Pass with score=None must NOT pollute no_gain_streak
        if (
            _is_judge_pass(sub.status)
            and not valid_scores
            and all(_is_judge_pass(p.status) for p in finished)
        ):
            if str(run.strategy_tag or "").startswith("probe_only:base_reanchor"):
                _resolve_base_reanchor_flag(
                    session,
                    space_id,
                    op_state,
                    run,
                    hv=None,
                    now=now,
                    failure_reason="parse_error:missing_score",
                )
            run.decision = "parse_error"
            run.next_action = "retry_measurement"
            run.fail_reason = "PARSE_ERROR: judge returned Pass without numeric score"
            run.updated_at = now
            emit_activity(
                session,
                space_id=space_id,
                op_slug=run.op_slug,
                actor_name="提测仲裁",
                kind="judge.parse_error",
                severity="warn",
                summary=(
                    f"{run.op_slug} 探针返回 Pass 但缺失有效 score（PARSE_ERROR），"
                    "已隔离，不计入 no_gain_streak"
                ),
                payload={
                    "run_id": str(run.id),
                    "submission_row_id": str(sub.id),
                    "error_class": "PARSE_ERROR",
                },
            )
            session.flush()
            return {
                "submission_row_id": str(sub.id),
                "action": "probe",
                "status": sub.status,
                "score": None,
                "error_code": "PARSE_ERROR",
                "run_decision": run.decision,
                "next_action": run.next_action,
                "base_rev": op_state.base_rev,
                "main_best_score": op_state.main_best_score,
                "bench_mode": op_state.bench_mode,
                "rollback_locked": op_cfg.rollback_locked if op_cfg else False,
            }

        if valid_scores:
            run.probe_median_score = float(statistics.median(valid_scores))
        if valid_hids:
            run.est_hid = float(statistics.median(valid_hids))
        if valid_hvs:
            run.hv = float(statistics.median(valid_hvs))

        # P1-1: probe_only / X-Ray runs record facts directly without entering promotion or escalation
        if _is_probe_only_run(run):
            run.decision = "probe_only_completed"
            run.next_action = "continue"
            run.fail_reason = ""
            run.updated_at = now
            # C3 (Round-2 fix HIGH #2): resolve base_reanchor flag on both success and failure to avoid permanent deadlock
            if str(run.strategy_tag or "").startswith("probe_only:base_reanchor"):
                _resolve_base_reanchor_flag(
                    session,
                    space_id,
                    op_state,
                    run,
                    hv=run.hv if _is_judge_pass(sub.status) else None,
                    now=now,
                    failure_reason=""
                    if (_is_judge_pass(sub.status) and run.hv is not None)
                    else f"reanchor_incomplete:{sub.status}",
                )
                if _is_judge_pass(sub.status) and effective_sub_vis_score is not None:
                    op_state.vis_mean = round(float(effective_sub_vis_score), 4)
            elif str(
                run.strategy_tag or ""
            ) == "probe_only:paired_baseline" and _is_judge_pass(sub.status):
                # Reconcile paired same-batch baseline onto target candidate run & probe record
                pmu_raw = (
                    dict(run.pmu_summary_json)
                    if isinstance(run.pmu_summary_json, dict)
                    else {}
                )
                target_run_id_str = str(pmu_raw.get("_paired_target_run_id") or "")
                target_probe_id_str = str(pmu_raw.get("_paired_target_probe_id") or "")
                # Only backfill previously unset OpState anchors for current base_rev (never lower global main_best_hv)
                if run.base_rev == op_state.base_rev:
                    if (
                        float(op_state.main_best_hv or 0.0) <= 0.0
                        and run.hv is not None
                        and float(run.hv) > 0.0
                    ):
                        op_state.main_best_hv = round(float(run.hv), 4)
                    if op_state.est_hid is None and run.est_hid is not None:
                        op_state.est_hid = round(float(run.est_hid), 4)
                    if (
                        op_state.vis_mean is None
                        and effective_sub_vis_score is not None
                    ):
                        op_state.vis_mean = round(float(effective_sub_vis_score), 4)
                if target_run_id_str:
                    try:
                        t_run = session.scalar(
                            select(ExperimentRun)
                            .where(
                                ExperimentRun.space_id == space_id,
                                ExperimentRun.id == UUID(target_run_id_str),
                            )
                            .with_for_update()
                        )
                        if t_run is not None:
                            t_pmu = (
                                dict(t_run.pmu_summary_json)
                                if isinstance(t_run.pmu_summary_json, dict)
                                else {}
                            )
                            pb_box = dict(t_pmu.get("_paired_baseline") or {})
                            pb_box.update(
                                {
                                    "status": "completed",
                                    "baseline_score": run.probe_median_score,
                                    "baseline_hv": run.hv,
                                    "baseline_vis_score": effective_sub_vis_score,
                                    "submitter_id": str(sub.submitter_id)
                                    if sub.submitter_id
                                    else None,
                                }
                            )
                            if (
                                t_run.probe_median_score is not None
                                and run.probe_median_score is not None
                            ):
                                pb_box["paired_delta_score"] = round(
                                    float(t_run.probe_median_score)
                                    - float(run.probe_median_score),
                                    4,
                                )
                            if t_run.hv is not None and run.hv is not None:
                                pb_box["paired_delta_hv"] = round(
                                    float(t_run.hv) - float(run.hv), 4
                                )
                            t_pmu["_paired_baseline"] = pb_box
                            t_run.pmu_summary_json = t_pmu
                            t_run.updated_at = now
                    except ValueError:
                        pass
                if target_probe_id_str:
                    try:
                        from app.platform.models import ProbeRecord

                        t_probe = session.scalar(
                            select(ProbeRecord)
                            .where(
                                ProbeRecord.space_id == space_id,
                                ProbeRecord.id == UUID(target_probe_id_str),
                            )
                            .with_for_update()
                        )
                        if t_probe is not None:
                            rm = dict(t_probe.raw_metrics_json or {})
                            p_d_score: float | None = None
                            p_d_hv: float | None = None
                            if run.probe_median_score is not None:
                                rm["baseline_score"] = float(run.probe_median_score)
                                if t_probe.score is not None:
                                    p_d_score = round(
                                        float(t_probe.score)
                                        - float(run.probe_median_score),
                                        4,
                                    )
                                    rm["paired_delta_score"] = p_d_score
                            if run.hv is not None:
                                rm["baseline_hv"] = float(run.hv)
                                t_hv = rm.get("hv")
                                if isinstance(t_hv, (int, float)) and not isinstance(
                                    t_hv, bool
                                ):
                                    p_d_hv = round(float(t_hv) - float(run.hv), 4)
                                    rm["paired_delta_hv"] = p_d_hv
                            # Re-evaluate noise flag if paired gain is genuinely positive and non-regressing
                            if (
                                p_d_score is not None
                                and p_d_score >= 0.1
                                and (p_d_hv is None or p_d_hv >= 0.0)
                            ) or (
                                p_d_hv is not None
                                and p_d_hv >= 0.005
                                and (p_d_score is None or p_d_score >= 0.0)
                            ):
                                t_probe.is_noise_only = False
                            t_probe.raw_metrics_json = rm
                            t_probe.updated_at = now
                    except ValueError:
                        pass
            elif _is_judge_pass(sub.status):
                # Backfill unset OpState anchors from valid passing probe_only runs
                if op_state.vis_mean is None and effective_sub_vis_score is not None:
                    op_state.vis_mean = round(float(effective_sub_vis_score), 4)
                if op_state.est_hid is None and run.est_hid is not None:
                    op_state.est_hid = round(float(run.est_hid), 4)
                if (
                    float(op_state.main_best_hv or 0.0) <= 0.0
                    and run.hv is not None
                    and float(run.hv) > 0.0
                ):
                    op_state.main_best_hv = round(float(run.hv), 4)
                # If paired baseline already finished before this candidate probe, compute paired deltas now
                pb_cur = (
                    dict((run.pmu_summary_json or {}).get("_paired_baseline") or {})
                    if isinstance(run.pmu_summary_json, dict)
                    else {}
                )
                if pb_cur.get("status") == "completed":
                    b_score = pb_cur.get("baseline_score")
                    b_hv = pb_cur.get("baseline_hv")
                    if (
                        run.probe_median_score is not None
                        and isinstance(b_score, (int, float))
                        and not isinstance(b_score, bool)
                    ):
                        pb_cur["paired_delta_score"] = round(
                            float(run.probe_median_score) - float(b_score), 4
                        )
                    if (
                        run.hv is not None
                        and isinstance(b_hv, (int, float))
                        and not isinstance(b_hv, bool)
                    ):
                        pb_cur["paired_delta_hv"] = round(
                            float(run.hv) - float(b_hv), 4
                        )
                    run.pmu_summary_json = {
                        **dict(run.pmu_summary_json or {}),
                        "_paired_baseline": pb_cur,
                    }
            emit_activity(
                session,
                space_id=space_id,
                op_slug=run.op_slug,
                actor_name=run.author_name or "提测仲裁",
                kind="judge.probe_only_completed",
                severity="info",
                summary=(
                    f"{run.op_slug} 轻量探针完成（{sub.status}，score={run.probe_median_score}，hv={run.hv}）"
                ),
                payload={
                    "run_id": str(run.id),
                    "score": run.probe_median_score,
                    "hv": run.hv,
                    "est_hid": run.est_hid,
                },
            )
            session.flush()
            return {
                "submission_row_id": str(sub.id),
                "action": "probe",
                "status": sub.status,
                "score": sub.score,
                "probe_median_score": run.probe_median_score,
                "hv": run.hv,
                "est_hid": run.est_hid,
                "run_decision": run.decision,
                "next_action": run.next_action,
                "base_rev": op_state.base_rev,
                "main_best_score": op_state.main_best_score,
                "bench_mode": op_state.bench_mode,
                "rollback_locked": op_cfg.rollback_locked if op_cfg else False,
            }

        # P1-2 + C2: Grey-zone auto 2-run retest (strictly triggered on grey zone or Δscore/Δhv conflict)
        from app.platform.probe_isolation import get_probe_isolation_cfg

        iso_cfg_retest = get_probe_isolation_cfg(op_cfg, session=session)
        if (
            not iso_cfg_retest.block_candidate_to_probe
            and expected_total == 1
            and _is_judge_pass(sub.status)
            and run.probe_median_score is not None
            and op_cfg is not None
        ):
            live_anchor, _peak_anchor = get_effective_main_anchor(op_state)
            delta_score = float(run.probe_median_score) - live_anchor
            base_hv_val = float(op_state.main_best_hv or 0.0)
            delta_hv = (
                float(run.hv) - base_hv_val
                if (run.hv is not None and base_hv_val > 0.0)
                else None
            )
            threshold_score = live_anchor + float(op_cfg.min_gain)
            clear_win = delta_score >= CLEAR_WIN_SCORE_DELTA and (
                delta_hv is None or delta_hv >= CLEAR_WIN_HV_DELTA
            )
            in_grey_zone = (
                abs(float(run.probe_median_score) - threshold_score)
                <= GREY_ZONE_HALF_WIDTH
            )
            sign_conflict = delta_hv is not None and (
                (delta_score > 0 and delta_hv < -SIGN_CONFLICT_HV_EPS)
                or (delta_score < 0 and delta_hv > SIGN_CONFLICT_HV_EPS)
            )
            if (in_grey_zone or sign_conflict) and not clear_win:
                if not policy.external(
                    space_id, "grey_retest", "probe", protected=("parent",)
                ):
                    run.decision = "material_review"
                    run.next_action = "halt"
                    run.fail_reason = "material_review_required"
                    session.flush()
                    return dict(
                        submission_row_id=str(sub.id),
                        action=sub.action,
                        status=sub.status,
                        score=sub.score,
                        run_decision=run.decision,
                        next_action=run.next_action,
                        attempts_done=1,
                        total_attempts=1,
                        grey_zone_retest_queued=False,
                        base_rev=op_state.base_rev,
                        main_best_score=live_anchor,
                        bench_mode=op_state.bench_mode,
                        rollback_locked=op_cfg.rollback_locked,
                    )
                for p in all_probes:
                    p.total_attempts = 2
                retest_sub = JudgeSubmission(
                    space_id=space_id,
                    op_slug=run.op_slug,
                    run_id=run.id,
                    action="probe",
                    target_kind="probe",
                    snapshot_id=run.snapshot_id,
                    queue_status="queued",
                    attempt_no=2,
                    total_attempts=2,
                )
                session.add(retest_sub)
                reason_tag = "sign_conflict" if sign_conflict else "grey_zone"
                emit_activity(
                    session,
                    space_id=space_id,
                    op_slug=run.op_slug,
                    actor_name="提测仲裁",
                    kind="judge.grey_zone_retest_queued",
                    severity="info",
                    summary=(
                        f"{run.op_slug} 探针落入{'Δscore/Δhv 冲突' if sign_conflict else '灰区'}"
                        f"（score={run.probe_median_score:.2f} vs 阈值 {threshold_score:.2f}），"
                        "已自动追加 P0 第 2 次复测"
                    ),
                    payload={
                        "run_id": str(run.id),
                        "reason": reason_tag,
                        "delta_score": round(delta_score, 4),
                        "delta_hv": round(delta_hv, 4)
                        if delta_hv is not None
                        else None,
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
                    "attempts_done": 1,
                    "total_attempts": 2,
                    "grey_zone_retest_queued": True,
                    "retest_reason": reason_tag,
                    "base_rev": op_state.base_rev,
                    "main_best_score": live_anchor,
                    "bench_mode": op_state.bench_mode,
                    "rollback_locked": op_cfg.rollback_locked,
                }

        pb_meta = (
            (run.pmu_summary_json or {}).get("_paired_baseline")
            if isinstance(run.pmu_summary_json, dict)
            else None
        )
        paired_base_hv = (
            float(pb_meta["baseline_hv"])
            if isinstance(pb_meta, dict)
            and isinstance(pb_meta.get("baseline_hv"), (int, float))
            and not isinstance(pb_meta.get("baseline_hv"), bool)
            and math.isfinite(float(pb_meta["baseline_hv"]))
            and float(pb_meta["baseline_hv"]) > 0.0
            else None
        )
        prev_hv = (
            paired_base_hv
            if paired_base_hv is not None
            else (op_state.main_best_hv if op_state.main_best_hv > 0.0 else None)
        )
        is_ce = detect_counterexample(
            run.local_proxy,
            prev_hv,
            run.hv,
            op_state.est_hid,
            run.est_hid,
        )
        run.is_counterexample = is_ce
        if _is_judge_pass(sub.status):
            if op_state.vis_mean is None and effective_sub_vis_score is not None:
                op_state.vis_mean = round(float(effective_sub_vis_score), 4)
            if op_state.est_hid is None and run.est_hid is not None:
                op_state.est_hid = round(float(run.est_hid), 4)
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

        from app.platform.probes import collect_correlation_series

        paired_points, ce_flags = collect_correlation_series(
            session, space_id, run.op_slug
        )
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
            # P0-2: Refresh live board score right before 6-condition promotion check (skipped in pytest)
            import os as _os

            if _os.getenv(
                "APEX_AUTO_INITIAL_BOARD_SYNC", "1"
            ) != "0" and not _os.getenv("PYTEST_CURRENT_TEST"):
                try:
                    workflow_svc.sync_board_for_space(
                        session,
                        space_id,
                        op_slug=run.op_slug,
                        actor_name="晋升前实时同步",
                        overwrite_scores=True,
                    )
                    session.refresh(op_state)
                except Exception as sync_exc:
                    emit_activity(
                        session,
                        space_id=space_id,
                        op_slug=run.op_slug,
                        actor_name="提测仲裁",
                        kind="board.sync_failed_pre_promote",
                        severity="warn",
                        summary=f"{run.op_slug} 晋升前实时榜同步失败：{str(sync_exc)[:160]}",
                        payload={"error": str(sync_exc)[:300]},
                    )
            approved, failed_reasons = evaluate_auto_promote_main(
                session, space_id, run
            )
            if approved and not policy.external(
                space_id, "promotion", "promote_main", protected=("snapshot",)
            ):
                approved = False
                failed_reasons = ["material_review_required"]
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
                live_rej, _peak_rej = get_effective_main_anchor(op_state)
                d_score_rej = (
                    float(run.probe_median_score) - live_rej
                    if run.probe_median_score is not None
                    else None
                )
                d_hv_rej = (
                    float(run.hv) - float(op_state.main_best_hv or 0.0)
                    if (
                        run.hv is not None and float(op_state.main_best_hv or 0.0) > 0.0
                    )
                    else None
                )
                if bool(run.is_counterexample) or (
                    d_score_rej is not None and d_score_rej <= -2.0
                ):
                    _append_kb_draft_card(
                        session,
                        space_id,
                        op_state,
                        run,
                        outcome="major_rejection",
                        score=run.probe_median_score,
                        delta_score=d_score_rej,
                        hv=run.hv,
                        delta_hv=d_hv_rej,
                        reason=reason_str,
                        now=now,
                    )
                if getattr(run, "command_task_id", None) is not None:
                    try:
                        from app.platform.command_center.dispatcher import (
                            close_linked_command_task,
                        )

                        with session.begin_nested():
                            close_linked_command_task(
                                session, space_id, run, actor_id="judge"
                            )
                    except Exception:
                        pass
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
        prev_main_best, prev_peak_best = get_effective_main_anchor(op_state)
        if (
            _is_judge_pass(sub.status)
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
            _update_score_tracking(
                op_state,
                live_score=float(sub.score),
                peak_score=max(prev_peak_best, float(sub.score)),
                now=now,
            )
            if sub.hv is not None:
                op_state.main_best_hv = float(sub.hv)
            elif run is not None and run.hv is not None:
                op_state.main_best_hv = float(run.hv)
            if sub.est_hid is not None:
                op_state.est_hid = float(sub.est_hid)
            elif run is not None and run.est_hid is not None:
                op_state.est_hid = float(run.est_hid)
            if effective_sub_vis_score is not None:
                op_state.vis_mean = round(float(effective_sub_vis_score), 4)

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
            _append_kb_draft_card(
                session,
                space_id,
                op_state,
                run,
                outcome="promoted",
                score=float(sub.score),
                delta_score=float(sub.score) - prev_main_best,
                hv=sub.hv if sub.hv is not None else (run.hv if run else None),
                delta_hv=None,
                reason="main_judge_promoted",
                now=now,
            )
            if run is not None and getattr(run, "command_task_id", None) is not None:
                try:
                    from app.platform.command_center.dispatcher import (
                        close_linked_command_task,
                    )

                    with session.begin_nested():
                        close_linked_command_task(
                            session, space_id, run, actor_id="judge"
                        )
                except Exception:
                    pass
            _trigger_skill_evolution(session, space_id)

        else:
            from app.platform.probe_isolation import get_probe_isolation_cfg

            iso_rb = get_probe_isolation_cfg(op_cfg, session=session)
            score_tol = (
                iso_rb.rollback_score_tolerance
                if iso_rb.block_candidate_to_probe
                else DEFAULT_MAIN_DROP_ROLLBACK
            )
            hv_tol = iso_rb.rollback_hv_tolerance
            score_regressed = sub.score is not None and sub.score < (
                prev_main_best - score_tol
            )
            hv_regressed = (
                iso_rb.block_candidate_to_probe
                and sub.hv is not None
                and float(op_state.main_best_hv or 0.0) > 0.0
                and float(sub.hv) < (float(op_state.main_best_hv) - hv_tol)
            )
            if not _is_judge_pass(sub.status) or score_regressed or hv_regressed:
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
                rollback_allowed = policy.external(
                    space_id, "auto_rollback", "rollback_main", protected=("golden",)
                )
                if rollback_allowed:
                    session.add(rollback_sub)
                if op_cfg is not None:
                    op_cfg.rollback_locked = True
                    op_cfg.updated_at = now
                if run is not None:
                    run.decision = (
                        "rolled_back" if rollback_allowed else "material_review"
                    )
                    run.next_action = "halt"
                    run.fail_reason = (
                        f"Main judge failed/regressed (status={sub.status}, score={sub.score}, "
                        f"hv={sub.hv}, prev_best={prev_main_best:.2f}); "
                        + (
                            "auto-rollback queued"
                            if rollback_allowed
                            else "rollback held for review"
                        )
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
                if not _is_judge_pass(sub.status):
                    trigger_desc = f"主号未 Pass（{sub.status}）"
                elif score_regressed:
                    trigger_desc = f"主号掉分超过阈值（{score_txt} vs 当前榜单基准 {prev_main_best:.2f}）"
                else:
                    hv_txt = f"{float(sub.hv):.4f}" if sub.hv is not None else "N/A"
                    trigger_desc = f"主号 hv 回归（{hv_txt} vs 当前基准 {float(op_state.main_best_hv or 0.0):.4f}）"
                emit_activity(
                    session,
                    space_id=space_id,
                    op_slug=sub.op_slug,
                    actor_name="提测仲裁",
                    kind="judge.auto_rollback_triggered"
                    if rollback_allowed
                    else "judge.rollback_held",
                    severity="error",
                    summary=(
                        f"{sub.op_slug} {trigger_desc}，已开启保护锁，"
                        + (
                            "已自动下发金快照回滚指令"
                            if rollback_allowed
                            else "外发关闭，回滚需人工复核"
                        )
                    ),
                    payload={
                        "submission_row_id": str(sub.id),
                        "rollback_snapshot_id": str(op_state.best_snapshot_id)
                        if op_state.best_snapshot_id
                        else None,
                        "status": sub.status,
                        "score": sub.score,
                        "hv": sub.hv,
                        "prev_best": prev_main_best,
                        "hv_regressed": hv_regressed,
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
                    actor_name=run.author_name
                    if (run and run.author_name)
                    else "提测仲裁",
                    kind="judge.main_no_gain",
                    severity="warn",
                    summary=(
                        f"{sub.op_slug} 主号 Pass 但未创新高"
                        f"（{score_txt} vs 当前榜单基准 {prev_main_best:.2f}）"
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
    target_kind: str,
    submission_row_id: UUID | None = None,
    submission_id: str | None = None,
    status: str,
    score: float | None = None,
    vis_times: dict[str, Any] | None = None,
    best_times: dict[str, Any] | None = None,
    est_hid: float | None = None,
    hv: float | None = None,
    vis_score: float | None = None,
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
    if not run or run.space_id != space_id or run.op_slug != op_slug:
        raise ApiError(409, "LOCAL_RUN_MISMATCH", "运行来源不符")
    from app.platform.probe_gate import is_main_diagnostic_run

    if target_kind == "main" and (
        _is_probe_only_run(run) or is_main_diagnostic_run(run)
    ):
        policy.deny(space_id, "local_report", "LOCAL_PURPOSE_MISMATCH", category="A")
    submission_id = _receipt_id(
        session, space_id, submission_id, exclude=submission_row_id
    )
    if not submission_id:
        raise ApiError(422, "LOCAL_RECEIPT_REQUIRED", "缺少来源回执")
    if submission_row_id is None:
        if target_kind == "main":
            policy.deny(space_id, "local_report", "MISSING_DISPATCH", category="A")
        # Legacy offline readings stay visible but cannot run the promotion state machine.
        sub = JudgeSubmission(
            space_id=space_id,
            op_slug=op_slug,
            run_id=run.id,
            action="probe",
            target_kind="probe",
            snapshot_id=run.snapshot_id,
            queue_status="canceled",
            submission_id=submission_id,
            status=status,
            score=score,
            vis_times_json=vis_times or {},
            best_times_json=best_times or {},
            est_hid=est_hid,
            hv=hv,
            reported_at=_utcnow(),
            error_message="UNVERIFIED_LOCAL_RECEIPT",
        )
        session.add(sub)
        session.flush()
        report_res = {
            "submission_row_id": str(sub.id),
            "acceptance": "pending",
            "source": "unverified_local",
        }
    else:
        sub = session.scalar(
            select(JudgeSubmission)
            .where(
                JudgeSubmission.space_id == space_id,
                JudgeSubmission.id == submission_row_id,
            )
            .with_for_update()
        )
        if (
            not sub
            or sub.run_id != run.id
            or sub.op_slug != op_slug
            or sub.target_kind != target_kind
            or sub.snapshot_id != run.snapshot_id
            or sub.queue_status != "dispatched"
            or sub.action != ("promote_main" if target_kind == "main" else "probe")
        ):
            policy.deny(
                space_id, "local_report", "LOCAL_PURPOSE_MISMATCH", category="A"
            )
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
            vis_score=vis_score,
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

    policy.require_external(
        space_id, "manual_rollback", "rollback_main", protected=("golden",)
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

    probe_subs = [
        s
        for s in submitters
        if s.kind == "probe" and s.status in {"online", "cooldown"}
    ]
    cooldowns = [_cooldown_remaining(s, now) for s in probe_subs]
    probe_pool_summary = {
        "online_count": len(probe_subs),
        "ready_count": sum(1 for c in cooldowns if c == 0),
        "next_ready_in_sec": min(cooldowns) if cooldowns else None,
        "recommended": select_best_probe_submitter(session, space_id, now=now),
    }

    return {
        "submitters": [_serialize_submitter(s, now) for s in submitters],
        "submissions": [_serialize_submission(s) for s in submissions],
        "queue": [_serialize_submission(s) for s in all_active],
        "queue_counts": queue_counts,
        "probe_pool_summary": probe_pool_summary,
    }
