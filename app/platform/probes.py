"""Unified Probe Ledger, Anti-Duplicate Reservation, Noise Tagging, and Shared Facts.

Reservations deduplicate probes by space, operator, kind, target and environment.
In-flight probes and distilled facts are shared by teammates in the same space.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.platform.events import emit_activity
from app.platform.models import JudgeSubmission, ProbeFact, ProbeRecord

logger = logging.getLogger(__name__)

VALID_PROBE_KINDS = frozenset(
    {"shape_bisect", "cold_scalar", "hidden_score", "node_noise", "ab_verify", "custom"}
)
VALID_PROBE_STATUSES = frozenset(
    {"reserved", "running", "completed", "failed", "cancelled"}
)
VALID_FACT_CONFIDENCE = frozenset({"low", "medium", "high"})
VALID_FACT_STATUS = frozenset({"verified", "pinned", "deprecated"})
IN_FLIGHT_TTL_MINUTES = 45


def _utcnow() -> datetime:
    return datetime.now(UTC)


def normalize_signature(probe_kind: str, target_signature: str) -> str:
    raw = (target_signature or "").strip().lower()
    cleaned = re.sub(r"\s+", " ", raw)[:150]
    if not cleaned:
        raise ApiError(
            422, "INVALID_PROBE_SIGNATURE", "探针目标签名（target_signature）不能为空"
        )
    return cleaned


def normalize_environment(environment: dict[str, Any] | None) -> str:
    clean = _clean_environment(environment)
    if not clean:
        return ""
    canonical = json.dumps(
        clean,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _clean_environment(environment: dict[str, Any] | None) -> dict[str, Any]:
    if not environment:
        return {}
    return {
        str(key).strip(): value
        for key, value in sorted(environment.items(), key=lambda item: str(item[0]))
        if str(key).strip()
    }


def _record_environment(rec: ProbeRecord) -> str:
    return str((rec.raw_metrics_json or {}).get("_scope_environment") or "")


def _probe_environment_matches(environment_key: str):
    return (
        func.coalesce(ProbeRecord.raw_metrics_json["_scope_environment"].astext, "")
        == environment_key
    )


def _reusable_probe_conditions():
    return (
        ProbeRecord.status == "completed",
        ProbeRecord.is_noise_only.is_(False),
        ~ProbeRecord.raw_metrics_json.has_key("_judge_sample"),
    )


def _classify_node_speed(
    rec: ProbeRecord, *, baseline_vis_score: float | None = None
) -> str | None:
    """Tag completed probes as fast_node / mid_node / slow_node from vis_score (Advantage 3)."""
    meta = rec.raw_metrics_json if isinstance(rec.raw_metrics_json, dict) else {}
    vis_score = meta.get("vis_score")
    if isinstance(vis_score, (int, float)) and not isinstance(vis_score, bool):
        vs = float(vis_score)
        if baseline_vis_score is not None and baseline_vis_score > 0.0:
            delta = vs - float(baseline_vis_score)
            if delta >= 2.0:
                return "fast_node"
            if delta <= -2.0:
                return "slow_node"
            return "mid_node"
        if vs >= 76.0:
            return "fast_node"
        if vs >= 70.0:
            return "mid_node"
        return "slow_node"
    if rec.node_noise_tag in {"fast_node", "mid_node", "slow_node"}:
        return rec.node_noise_tag
    return None


def _serialize_record(rec: ProbeRecord) -> dict[str, Any]:
    meta = rec.raw_metrics_json if isinstance(rec.raw_metrics_json, dict) else {}
    return {
        "id": str(rec.id),
        "space_id": str(rec.space_id),
        "op_slug": rec.op_slug,
        "probe_kind": rec.probe_kind,
        "target_signature": rec.target_signature,
        "hypothesis": rec.hypothesis,
        "author_name": rec.author_name,
        "status": rec.status,
        "submission_id": rec.submission_id,
        "judge_submission_id": str(rec.judge_submission_id)
        if rec.judge_submission_id
        else None,
        "run_id": str(rec.run_id) if rec.run_id else None,
        "attempt_no": rec.attempt_no,
        "total_attempts": rec.total_attempts,
        "score": rec.score,
        "vis_times": rec.vis_times_json,
        "est_hid": rec.est_hid,
        "hv": meta.get("hv"),
        "node_noise_tag": rec.node_noise_tag,
        "node_speed_band": _classify_node_speed(rec),
        "is_noise_only": bool(rec.is_noise_only),
        "raw_metrics": dict(meta),
        "conclusion": rec.conclusion,
        "reported_at": rec.reported_at.isoformat() if rec.reported_at else None,
        "created_at": rec.created_at.isoformat() if rec.created_at else None,
        "updated_at": rec.updated_at.isoformat() if rec.updated_at else None,
    }


def _serialize_fact(fact: ProbeFact) -> dict[str, Any]:
    return {
        "id": str(fact.id),
        "space_id": str(fact.space_id),
        "op_slug": fact.op_slug,
        "probe_record_id": str(fact.probe_record_id) if fact.probe_record_id else None,
        "target_signature": fact.target_signature,
        "category": fact.category,
        "fact_text": fact.fact_text,
        "confidence": fact.confidence,
        "status": fact.status,
        "created_by": fact.created_by,
        "created_at": fact.created_at.isoformat() if fact.created_at else None,
        "updated_at": fact.updated_at.isoformat() if fact.updated_at else None,
    }


def query_probes(
    session: Session,
    space_id: UUID,
    *,
    op_slug: str | None = None,
    include_deprecated: bool = False,
    limit: int = 80,
) -> dict[str, Any]:
    """List shared probe records, distilled facts, and per-op counts."""
    rec_stmt = select(ProbeRecord).where(ProbeRecord.space_id == space_id)
    fact_stmt = select(ProbeFact).where(ProbeFact.space_id == space_id)
    if op_slug:
        rec_stmt = rec_stmt.where(ProbeRecord.op_slug == op_slug)
        fact_stmt = fact_stmt.where(ProbeFact.op_slug == op_slug)
    if not include_deprecated:
        fact_stmt = fact_stmt.where(ProbeFact.status != "deprecated")

    records = list(
        session.scalars(
            rec_stmt.order_by(
                func.coalesce(ProbeRecord.reported_at, ProbeRecord.created_at).desc(),
                ProbeRecord.created_at.desc(),
            ).limit(max(1, min(limit, 200)))
        ).all()
    )
    facts = list(
        session.scalars(
            fact_stmt.order_by(
                ProbeFact.status.asc(), ProbeFact.created_at.desc()
            ).limit(200)
        ).all()
    )

    cutoff = _utcnow() - timedelta(minutes=IN_FLIGHT_TTL_MINUTES)
    stats_by_op: dict[str, dict[str, int]] = {}
    for r in records:
        st = stats_by_op.setdefault(
            r.op_slug, {"total": 0, "completed": 0, "in_flight": 0, "facts": 0}
        )
        st["total"] += 1
        if r.status == "completed":
            st["completed"] += 1
        elif (
            r.status in {"reserved", "running"}
            and r.created_at
            and r.created_at >= cutoff
        ):
            st["in_flight"] += 1
    for f in facts:
        if f.status != "deprecated":
            st = stats_by_op.setdefault(
                f.op_slug, {"total": 0, "completed": 0, "in_flight": 0, "facts": 0}
            )
            st["facts"] += 1

    return {
        "op_slug": op_slug,
        "records": [_serialize_record(r) for r in records],
        "facts": [_serialize_fact(f) for f in facts],
        "stats_by_op": stats_by_op,
        "limit_policy": "unlimited_with_dedup",
    }


def reserve_probe(
    session: Session,
    space_id: UUID,
    *,
    op_slug: str,
    probe_kind: str = "hidden_score",
    target_signature: str,
    hypothesis: str = "",
    author_name: str = "Agent",
    force: bool = False,
    directive_id: UUID | None = None,
    mechanism_tags: list[str] | None = None,
    override_ban: bool = False,
    environment: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Reserve a probe before submitting; intercepts duplicates, in-flight collisions, and banned hypotheses."""
    clean_op = (op_slug or "").strip()
    if not clean_op:
        raise ApiError(422, "INVALID_OP_SLUG", "题目 op_slug 不能为空")
    kind = (probe_kind or "hidden_score").strip()
    if kind not in VALID_PROBE_KINDS:
        kind = "custom"
    sig = normalize_signature(kind, target_signature)
    environment_key = normalize_environment(environment)
    environment_payload = _clean_environment(environment)
    clean_tags = [
        str(t).strip().lower()[:40] for t in (mechanism_tags or []) if str(t).strip()
    ][:6]
    from app.platform.brain_tools import is_xray_probe

    is_xray_probe_flag = is_xray_probe(kind, sig)
    if not is_xray_probe_flag:
        from app.platform import commander as commander_svc

        banned = commander_svc.check_banned_hypothesis(
            session,
            space_id,
            clean_op,
            target_signature=sig,
            hypothesis=hypothesis,
            mechanism_tags=clean_tags,
        )
        if banned is not None:
            if not override_ban:
                raise ApiError(
                    409,
                    "HYPOTHESIS_BANNED",
                    f"已被生效中的 BAN_HYPOTHESIS 指令拦截（{banned['title']}，"
                    f"命中标签={','.join(banned['matched_tags'])}）。"
                    f"若确有全新证据需复验，请显式传 override_ban=true。",
                )
            emit_activity(
                session,
                space_id=space_id,
                op_slug=clean_op,
                actor_name=(author_name or "Agent").strip()[:80],
                kind="probe.ban_overridden",
                severity="warn",
                summary=f"覆盖 BAN_HYPOTHESIS 预约探针 {clean_op} · {sig}（原禁令：{banned['title']}）",
                payload={
                    "directive_id": banned["directive_id"],
                    "target_signature": sig,
                    "matched_tags": banned["matched_tags"],
                },
            )
    if directive_id is not None:
        from app.platform.models import CommanderDirective

        dir_row = session.scalar(
            select(CommanderDirective).where(
                CommanderDirective.space_id == space_id,
                CommanderDirective.id == directive_id,
                CommanderDirective.op_slug == clean_op,
                CommanderDirective.directive_kind == "REQUEST_PROBE",
                CommanderDirective.status == "active",
            )
        )
        if dir_row is None:
            raise ApiError(
                422,
                "INVALID_DIRECTIVE_ID",
                "directive_id 必须是本题生效中的 REQUEST_PROBE 指令",
            )

    # Serialize reservations and expiration within the same scope.
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
        {"lock_key": f"probe:{space_id}:{clean_op}:{kind}:{environment_key}:{sig}"},
    )
    cutoff = _utcnow() - timedelta(minutes=IN_FLIGHT_TTL_MINUTES)
    scope_conditions = (
        ProbeRecord.space_id == space_id,
        ProbeRecord.op_slug == clean_op,
        ProbeRecord.probe_kind == kind,
        ProbeRecord.target_signature == sig,
        _probe_environment_matches(environment_key),
    )
    # Expire stale in-flight reservations for this signature
    stale_recs = list(
        session.scalars(
            select(ProbeRecord)
            .where(
                *scope_conditions,
                ProbeRecord.status.in_(("reserved", "running")),
                ProbeRecord.created_at < cutoff,
            )
            .with_for_update()
        ).all()
    )
    for sr in stale_recs:
        sr.status = "cancelled"
        sr.updated_at = _utcnow()
    if stale_recs:
        session.flush()

    if not force:
        completed_rec = session.scalar(
            select(ProbeRecord)
            .where(*scope_conditions, *_reusable_probe_conditions())
            .order_by(ProbeRecord.created_at.desc(), ProbeRecord.id.desc())
            .limit(1)
        )
        existing_facts = list(
            session.scalars(
                select(ProbeFact)
                .join(ProbeRecord, ProbeFact.probe_record_id == ProbeRecord.id)
                .where(
                    *scope_conditions,
                    *_reusable_probe_conditions(),
                    ProbeFact.space_id == space_id,
                    ProbeFact.op_slug == clean_op,
                    ProbeFact.target_signature == sig,
                    ProbeFact.status.in_(("verified", "pinned")),
                )
                .order_by(ProbeFact.created_at.desc())
                .limit(10)
            ).all()
        )
        if existing_facts or completed_rec is not None:
            return {
                "action": "DUPLICATE_REUSED",
                "reused": True,
                "message": "该题目已存在相同目标签名的探针结论，已直接复用历史结果，无需重复打探针。",
                "existing_record": _serialize_record(completed_rec)
                if completed_rec
                else None,
                "existing_facts": [_serialize_fact(f) for f in existing_facts],
            }

        in_flight = session.scalar(
            select(ProbeRecord)
            .where(
                *scope_conditions,
                ProbeRecord.status.in_(("reserved", "running")),
                ProbeRecord.created_at >= cutoff,
            )
            .order_by(ProbeRecord.created_at.desc(), ProbeRecord.id.desc())
            .limit(1)
        )
        if in_flight is not None:
            return {
                "action": "IN_FLIGHT_WAIT",
                "reused": True,
                "message": (
                    f"队友/Agent（{in_flight.author_name or '未知'}）正在执行相同探针「{sig}」，"
                    "请等待共享结果，避免撞车浪费。"
                ),
                "in_flight_record": _serialize_record(in_flight),
            }

    # Advantage 1 (Round-2 fix HIGH #1): Enforce soft_probe_cap AFTER dedup/in-flight reuse and stale expiry
    if not force and not is_xray_probe_flag:
        from app.platform.models import OpConfig
        from app.platform.ranking import default_soft_probe_cap

        op_cfg = session.scalar(
            select(OpConfig).where(
                OpConfig.space_id == space_id, OpConfig.op_slug == clean_op
            )
        )
        if op_cfg is not None:
            cfg_prof = (
                op_cfg.bench_profile_json
                if isinstance(op_cfg.bench_profile_json, dict)
                else {}
            )
            soft_cap = cfg_prof.get("soft_probe_cap")
            if not isinstance(soft_cap, int) or isinstance(soft_cap, bool):
                soft_cap = default_soft_probe_cap(op_cfg.difficulty_weight)
            if isinstance(soft_cap, int) and soft_cap > 0:
                used_count = int(
                    session.scalar(
                        select(func.count(ProbeRecord.id)).where(
                            ProbeRecord.space_id == space_id,
                            ProbeRecord.op_slug == clean_op,
                            ProbeRecord.is_noise_only.is_(False),
                            or_(
                                ProbeRecord.status == "completed",
                                and_(
                                    ProbeRecord.status.in_(("reserved", "running")),
                                    ProbeRecord.created_at >= cutoff,
                                ),
                            ),
                            ~ProbeRecord.raw_metrics_json.has_key("_judge_sample"),
                        )
                    )
                    or 0
                )
                if used_count >= soft_cap:
                    return {
                        "ok": False,
                        "action": "SOFT_PROBE_CAP_REACHED",
                        "reused": False,
                        "error_code": "SOFT_PROBE_CAP_REACHED",
                        "probe_count": used_count,
                        "soft_probe_cap": soft_cap,
                        "message": (
                            f"{clean_op} 已触及探针软上限（{used_count}/{soft_cap}），"
                            "请优先将配额留给 ×3/×2 高权重题；若确需突破请传 force=true。"
                        ),
                    }

    wo_meta: dict[str, Any] = {}
    if directive_id is not None:
        wo_meta["directive_id"] = str(directive_id)
    if clean_tags:
        wo_meta["mechanism_tags"] = clean_tags
    rec = ProbeRecord(
        space_id=space_id,
        op_slug=clean_op,
        probe_kind=kind,
        target_signature=sig,
        hypothesis=(hypothesis or "").strip()[:400],
        author_name=(author_name or "Agent").strip()[:80],
        status="reserved",
        raw_metrics_json={
            **({"_work_order": wo_meta} if wo_meta else {}),
            **({"_scope_environment": environment_key} if environment_key else {}),
            **(
                {"_scope_environment_payload": environment_payload}
                if environment_payload
                else {}
            ),
        },
    )
    session.add(rec)
    session.flush()
    emit_activity(
        session,
        space_id=space_id,
        op_slug=clean_op,
        actor_name=rec.author_name,
        kind="probe.reserved",
        severity="info",
        summary=f"预约探针 {clean_op} · [{kind}] {sig}",
        payload={
            "probe_id": str(rec.id),
            "op_slug": clean_op,
            "probe_kind": kind,
            "target_signature": sig,
        },
    )
    return {
        "action": "PROCEED",
        "reused": False,
        "message": "探针预约通过（无重复碰撞），执行完请务必回传结果与提炼事实供全队共享。",
        "probe": _serialize_record(rec),
    }


def _detect_noise_only(
    session: Session,
    space_id: UUID,
    op_slug: str,
    score: float | None,
    *,
    environment_key: str,
    exclude_id: UUID | None = None,
) -> bool:
    """Compare score delta against historical node_noise spread (excluding current record)."""
    if score is None or not math.isfinite(float(score)):
        return False
    prev_stmt = select(ProbeRecord).where(
        ProbeRecord.space_id == space_id,
        ProbeRecord.op_slug == op_slug,
        ProbeRecord.status == "completed",
        ProbeRecord.probe_kind == "node_noise",
        ProbeRecord.score.is_not(None),
        _probe_environment_matches(environment_key),
    )
    if exclude_id is not None:
        prev_stmt = prev_stmt.where(ProbeRecord.id != exclude_id)
    prev = list(
        session.scalars(
            prev_stmt.order_by(ProbeRecord.created_at.desc()).limit(6)
        ).all()
    )
    if len(prev) < 2:
        return False
    scores = [float(p.score) for p in prev if p.score is not None]
    spread = max(scores) - min(scores)
    if spread <= 0:
        return False
    recent_stmt = select(ProbeRecord).where(
        ProbeRecord.space_id == space_id,
        ProbeRecord.op_slug == op_slug,
        *_reusable_probe_conditions(),
        ProbeRecord.score.is_not(None),
        _probe_environment_matches(environment_key),
    )
    if exclude_id is not None:
        recent_stmt = recent_stmt.where(ProbeRecord.id != exclude_id)
    recent = session.scalar(
        recent_stmt.order_by(ProbeRecord.created_at.desc()).limit(1)
    )
    if recent is None or recent.score is None:
        return False
    return abs(float(score) - float(recent.score)) <= spread


def _close_command_center_probe_tasks(
    session: Session,
    space_id: UUID,
    record: ProbeRecord,
    *,
    actor_name: str,
) -> None:
    """Feed one finalized probe back into every linked Command Center task.

    A reservation can be shared by several tasks when the ledger reports an
    in-flight or historical duplicate.  Each linked task receives the same
    durable report and evidence references.  Probe failures become failed
    tasks, while cancellations remain blocked for an explicit human decision.
    Errors are isolated in savepoints so a reporting problem never erases the
    probe result itself.
    """
    from app.platform.command_center.dispatcher import close_linked_probe_tasks

    close_linked_probe_tasks(session, space_id, record, actor_name=actor_name)


def complete_probe(
    session: Session,
    space_id: UUID,
    *,
    probe_id: UUID | None = None,
    op_slug: str | None = None,
    probe_kind: str | None = None,
    target_signature: str | None = None,
    hypothesis: str = "",
    status: str = "completed",
    submission_id: str | None = None,
    score: float | None = None,
    vis_times: list[Any] | dict[str, Any] | None = None,
    est_hid: float | None = None,
    node_noise_tag: str | None = None,
    raw_metrics: dict[str, Any] | None = None,
    conclusion: str = "",
    facts: list[dict[str, Any]] | None = None,
    actor_name: str = "Agent",
    is_maintainer: bool = False,
    directive_id: UUID | None = None,
    environment: dict[str, Any] | None = None,
    run_id: UUID | None = None,
    total_attempts: int | None = None,
) -> dict[str, Any]:
    """Record probe outcome and distill permanent shared facts into probe_facts."""
    st = (status or "completed").strip()
    if st not in VALID_PROBE_STATUSES:
        raise ApiError(422, "INVALID_PROBE_STATUS", f"不支持的探针状态 '{st}'")
    if score is not None and not math.isfinite(float(score)):
        raise ApiError(422, "INVALID_SCORE", "score 必须是有限数值")
    if est_hid is not None and not math.isfinite(float(est_hid)):
        raise ApiError(422, "INVALID_EST_HID", "est_hid 必须是有限数值")

    rec: ProbeRecord | None = None
    environment_key = normalize_environment(environment)
    if probe_id is not None:
        rec = session.scalar(
            select(ProbeRecord)
            .where(ProbeRecord.space_id == space_id, ProbeRecord.id == probe_id)
            .with_for_update()
        )
        if rec is None:
            raise ApiError(404, "PROBE_NOT_FOUND", "探针记录不存在")
        if op_slug and rec.op_slug != (op_slug or "").strip():
            raise ApiError(409, "PROBE_OP_MISMATCH", "探针记录与传入 op_slug 不匹配")
        supplied_kind = (probe_kind or "").strip()
        if (
            supplied_kind
            and supplied_kind in VALID_PROBE_KINDS
            and rec.probe_kind != supplied_kind
        ):
            raise ApiError(
                409, "PROBE_KIND_MISMATCH", "探针记录与传入 probe_kind 不匹配"
            )
        supplied_signature = (target_signature or "").strip()
        if (
            supplied_signature
            and normalize_signature(rec.probe_kind, supplied_signature)
            != rec.target_signature
        ):
            raise ApiError(
                409,
                "PROBE_SIGNATURE_MISMATCH",
                "探针记录与传入 target_signature 不匹配",
            )
        record_environment = _record_environment(rec)
        if record_environment and not environment_key:
            raise ApiError(
                409,
                "PROBE_ENVIRONMENT_REQUIRED",
                "该探针已绑定执行环境，回报时必须提供相同 environment",
            )
        if environment_key and record_environment not in ("", environment_key):
            raise ApiError(
                409, "PROBE_ENVIRONMENT_MISMATCH", "探针记录与执行环境不匹配"
            )
        if rec.status in {"completed", "failed", "cancelled"} and not is_maintainer:
            raise ApiError(409, "PROBE_ALREADY_FINALIZED", "该探针记录已终结，无法覆写")
    else:
        clean_op = (op_slug or "").strip()
        if not clean_op:
            raise ApiError(422, "INVALID_OP_SLUG", "缺少 op_slug")
        kind = probe_kind if probe_kind in VALID_PROBE_KINDS else "hidden_score"
        sig = normalize_signature(
            kind,
            target_signature
            or f"{kind}:{submission_id or _utcnow().strftime('%Y%m%d%H%M%S')}",
        )
        rec = session.scalar(
            select(ProbeRecord)
            .where(
                ProbeRecord.space_id == space_id,
                ProbeRecord.op_slug == clean_op,
                ProbeRecord.probe_kind == kind,
                ProbeRecord.target_signature == sig,
                ProbeRecord.status.in_(("reserved", "running")),
                ProbeRecord.created_at
                >= _utcnow() - timedelta(minutes=IN_FLIGHT_TTL_MINUTES),
                _probe_environment_matches(environment_key),
            )
            .order_by(ProbeRecord.created_at.desc(), ProbeRecord.id.desc())
            .limit(1)
            .with_for_update()
        )
        if rec is None:
            rec = ProbeRecord(
                space_id=space_id,
                op_slug=clean_op,
                probe_kind=kind,
                target_signature=sig,
                hypothesis=(hypothesis or "").strip()[:400],
                author_name=(actor_name or "Agent").strip()[:80],
                status="reserved",
                raw_metrics_json={
                    **(
                        {"_scope_environment": environment_key}
                        if environment_key
                        else {}
                    ),
                    **(
                        {"_scope_environment_payload": _clean_environment(environment)}
                        if environment
                        else {}
                    ),
                },
            )
            session.add(rec)

    # Detect noise BEFORE mutating status so autoflush never compares against itself
    noise_flag = (
        _detect_noise_only(
            session,
            space_id,
            rec.op_slug,
            score,
            environment_key=_record_environment(rec) or environment_key,
            exclude_id=rec.id,
        )
        if score is not None
        else False
    )
    previous_status = rec.status
    rec.status = st
    if run_id is not None:
        rec.run_id = run_id
    if total_attempts is not None:
        rec.total_attempts = total_attempts
    if submission_id is not None:
        rec.submission_id = str(submission_id).strip()[:80] or None
    if score is not None:
        rec.is_noise_only = noise_flag
        rec.score = float(score)
    if vis_times is not None:
        rec.vis_times_json = (
            dict(vis_times) if isinstance(vis_times, dict) else list(vis_times)
        )
    if est_hid is not None:
        rec.est_hid = float(est_hid)
    if node_noise_tag is not None:
        rec.node_noise_tag = str(node_noise_tag).strip()[:32] or None
    if raw_metrics is not None or (environment_key and not _record_environment(rec)):
        merged = dict(rec.raw_metrics_json or {})
        for mk, mv in (raw_metrics or {}).items():
            if not str(mk).startswith("_"):
                merged[mk] = mv
        if environment_key and not _record_environment(rec):
            merged["_scope_environment"] = environment_key
            merged["_scope_environment_payload"] = _clean_environment(environment)
        rec.raw_metrics_json = merged
    if conclusion:
        rec.conclusion = conclusion.strip()[:600]
    completed_at = _utcnow()
    if st == "completed" and (
        rec.reported_at is None or previous_status in {"reserved", "running"}
    ):
        rec.reported_at = completed_at
    rec.updated_at = completed_at
    session.flush()

    if previous_status == "completed" and st in {"completed", "failed", "cancelled"}:
        session.query(ProbeFact).filter(
            ProbeFact.space_id == space_id,
            ProbeFact.probe_record_id == rec.id,
            ProbeFact.status == "verified",
        ).update({ProbeFact.status: "deprecated"}, synchronize_session=False)

    created_facts: list[ProbeFact] = []
    can_distill = st == "completed" and not rec.is_noise_only
    fact_inputs = list(facts or [])[:20] if can_distill else []
    if not fact_inputs and can_distill and rec.conclusion:
        fact_inputs.append(
            {
                "category": rec.probe_kind,
                "fact_text": rec.conclusion,
                "confidence": "high",
            }
        )
    for item in fact_inputs:
        if isinstance(item, str):
            text_val = item.strip()
            cat = rec.probe_kind
            conf = "high"
        elif isinstance(item, dict):
            text_val = str(item.get("fact_text") or item.get("text") or "").strip()
            cat = str(item.get("category") or rec.probe_kind).strip()[:32]
            conf = str(item.get("confidence") or "high").strip().lower()
        else:
            continue
        if not text_val:
            continue
        if conf not in VALID_FACT_CONFIDENCE:
            conf = "medium"
        fact = ProbeFact(
            space_id=space_id,
            op_slug=rec.op_slug,
            probe_record_id=rec.id,
            target_signature=rec.target_signature,
            category=cat or "general",
            fact_text=text_val[:600],
            confidence=conf,
            status="verified",
            created_by=(actor_name or rec.author_name or "Agent").strip()[:80],
        )
        session.add(fact)
        created_facts.append(fact)

    session.flush()
    score_txt = f"得分 {rec.score:.2f}" if rec.score is not None else st
    emit_activity(
        session,
        space_id=space_id,
        op_slug=rec.op_slug,
        actor_name=(actor_name or rec.author_name or "Agent").strip()[:80],
        kind="probe.completed",
        severity="info",
        summary=(
            f"探针回流 {rec.op_slug} · {rec.target_signature}（{score_txt}"
            f"{'，沉淀 ' + str(len(created_facts)) + ' 条共享事实' if created_facts else ''}）"
        ),
        payload={
            "probe_id": str(rec.id),
            "op_slug": rec.op_slug,
            "score": rec.score,
            "facts_added": len(created_facts),
        },
    )
    auto_fulfilled: list[str] = []
    if st == "completed":
        from app.platform import commander as commander_svc

        wo_info = (rec.raw_metrics_json or {}).get("_work_order")
        linked_dir_id = directive_id
        if (
            linked_dir_id is None
            and isinstance(wo_info, dict)
            and wo_info.get("directive_id")
        ):
            try:
                linked_dir_id = UUID(str(wo_info["directive_id"]))
            except ValueError:
                linked_dir_id = None
        from app.platform.models import CommanderDirective

        verified_ids: list[str] = []
        if linked_dir_id is not None:
            auto_fulfilled = commander_svc.auto_fulfill_directives(
                session,
                space_id,
                op_slug=rec.op_slug,
                directive_ids=[linked_dir_id],
                kinds={"REQUEST_PROBE"},
                reason=f"关联探针已实测回流（{rec.target_signature}, score={rec.score}）",
                actor_name=(actor_name or rec.author_name or "Agent").strip()[:80],
            )
            verified_ids = auto_fulfilled
        else:
            active_probe_dirs = list(
                session.scalars(
                    select(CommanderDirective).where(
                        CommanderDirective.space_id == space_id,
                        CommanderDirective.op_slug == rec.op_slug,
                        CommanderDirective.directive_kind == "REQUEST_PROBE",
                        CommanderDirective.status == "active",
                    )
                ).all()
            )
            sig_low = rec.target_signature.lower()
            matched_ids: list[UUID] = []
            if len(sig_low) >= 6:
                sig_pat = re.compile(
                    r"(?<![a-z0-9_])" + re.escape(sig_low) + r"(?![a-z0-9_])"
                )
                matched_ids = [
                    d.id
                    for d in active_probe_dirs
                    if sig_pat.search((d.title or "").lower())
                    or sig_pat.search((d.body or "").lower())
                ]
            if matched_ids:
                auto_fulfilled = commander_svc.auto_fulfill_directives(
                    session,
                    space_id,
                    op_slug=rec.op_slug,
                    directive_ids=matched_ids,
                    kinds={"REQUEST_PROBE"},
                    reason=f"命中目标签名探针回流（{rec.target_signature}）",
                    actor_name=(actor_name or rec.author_name or "Agent").strip()[:80],
                )
                verified_ids = auto_fulfilled

        for vid_str in verified_ids:
            d_row = session.scalar(
                select(CommanderDirective).where(
                    CommanderDirective.space_id == space_id,
                    CommanderDirective.id == UUID(vid_str),
                )
            )
            if d_row is not None:
                c_json = dict(d_row.criteria_json or {})
                wo_box = dict(c_json.get("work_order") or {})
                wo_box.update(
                    {
                        "verification_status": "verified",
                        "verified_by_probe_id": str(rec.id),
                        "verified_sig": rec.target_signature,
                        "verified_score": rec.score,
                        "verified_est_hid": rec.est_hid,
                    }
                )
                c_json["work_order"] = wo_box
                d_row.criteria_json = c_json
        if verified_ids:
            session.flush()
    if (
        st == "completed"
        and rec.probe_kind == "shape_bisect"
        and isinstance(raw_metrics, dict)
    ):
        hmap = raw_metrics.get("headroom_map")
        bweights = raw_metrics.get("bucket_weights")
        if isinstance(hmap, list) or isinstance(bweights, dict):
            from app.platform.models import OpConfig, OpState

            op_st = session.scalar(
                select(OpState)
                .where(OpState.space_id == space_id, OpState.op_slug == rec.op_slug)
                .with_for_update()
            )
            op_cfg = session.scalar(
                select(OpConfig)
                .where(OpConfig.space_id == space_id, OpConfig.op_slug == rec.op_slug)
                .with_for_update()
            )
            if op_st is not None and isinstance(hmap, list):
                dos = dict(op_st.dossier_json or {})
                dos["headroom_map"] = hmap[:16]
                op_st.dossier_json = dos
            clean_bw = (
                {
                    str(k): float(v)
                    for k, v in bweights.items()
                    if isinstance(v, (int, float))
                    and not isinstance(v, bool)
                    and math.isfinite(float(v))
                    and float(v) >= 0.0
                }
                if isinstance(bweights, dict)
                else {}
            )
            if op_cfg is not None and (isinstance(hmap, list) or clean_bw):
                prof = dict(op_cfg.bench_profile_json or {})
                if isinstance(hmap, list):
                    prof["headroom_map"] = hmap[:16]
                if clean_bw:
                    prof["bucket_weights"] = clean_bw
                prof["profile_version"] = int(prof.get("profile_version") or 1) + 1
                op_cfg.bench_profile_json = prof
            session.flush()
    if st in {"completed", "failed", "cancelled"}:
        _close_command_center_probe_tasks(
            session,
            space_id,
            rec,
            actor_name=(actor_name or rec.author_name or "Agent").strip()[:80],
        )
    return {
        "probe": _serialize_record(rec),
        "facts": [_serialize_fact(f) for f in created_facts],
        "auto_fulfilled_directives": auto_fulfilled,
    }


def reap_expired_probes(session: Session, space_id: UUID) -> int:
    """Expire stale reserved/running probe records older than 45 minutes so UI & dedup stay clean."""
    now = _utcnow()
    stale = list(
        session.scalars(
            select(ProbeRecord).where(
                ProbeRecord.space_id == space_id,
                ProbeRecord.status.in_(("reserved", "running")),
                ProbeRecord.created_at < now - timedelta(minutes=45),
            )
        ).all()
    )
    for rec in stale:
        rec.status = "cancelled"
        if not rec.conclusion:
            rec.conclusion = "探针预约超过 45 分钟未回流，已自动回收释放"
        rec.updated_at = now
    if stale:
        session.flush()
    return len(stale)


def record_judge_probe_sample(
    session: Session,
    sub: JudgeSubmission,
    *,
    probe_id: UUID | None,
    target_signature: str | None,
    environment: dict[str, Any] | None,
    actor_name: str,
) -> None:
    """Keep a denoising attempt as evidence without finalizing its reservation."""
    linked = (
        session.scalar(
            select(ProbeRecord).where(
                ProbeRecord.space_id == sub.space_id,
                ProbeRecord.op_slug == sub.op_slug,
                ProbeRecord.id == probe_id,
            )
        )
        if probe_id is not None
        else None
    )
    scope = {
        key: value
        for key, value in ((linked.raw_metrics_json or {}) if linked else {}).items()
        if key in {"_scope_environment", "_scope_environment_payload"}
    }
    if environment:
        scope["_scope_environment"] = normalize_environment(environment)
        scope["_scope_environment_payload"] = _clean_environment(environment)
    kind = linked.probe_kind if linked is not None else "hidden_score"
    signature = (
        linked.target_signature
        if linked is not None
        else normalize_signature(kind, target_signature or f"judge_probe:{sub.run_id}")
    )
    passed = (sub.status or "").strip().lower() in {"pass", "accepted"}
    session.add(
        ProbeRecord(
            space_id=sub.space_id,
            run_id=sub.run_id,
            judge_submission_id=sub.id,
            op_slug=sub.op_slug,
            probe_kind=kind,
            target_signature=signature,
            author_name=actor_name[:80],
            status="completed" if passed else "failed",
            submission_id=sub.submission_id,
            score=sub.score,
            vis_times_json=sub.vis_times_json,
            est_hid=sub.est_hid,
            raw_metrics_json={
                **scope,
                "_judge_sample": True,
                "reservation_id": str(linked.id) if linked is not None else None,
                "hv": sub.hv,
                "judge_status": sub.status,
                "error_message": sub.error_message,
            },
            attempt_no=sub.attempt_no,
            total_attempts=sub.total_attempts,
            reported_at=sub.reported_at,
        )
    )
    session.flush()


def record_probe_from_judge(
    session: Session,
    space_id: UUID,
    *,
    op_slug: str,
    submission_id: str | None,
    score: float | None,
    vis_times: list[Any] | dict[str, Any] | None,
    est_hid: float | None,
    hv: float | None,
    status: str,
    actor_name: str,
    hypothesis: str = "",
    probe_id: UUID | None = None,
    target_signature: str | None = None,
    environment: dict[str, Any] | None = None,
    run_id: UUID | None = None,
    total_attempts: int | None = None,
    pass_count: int | None = None,
    vis_score: float | None = None,
) -> dict[str, Any]:
    """Auto-sync completed probe judge submissions into the unified probe ledger (savepoint-isolated)."""
    try:
        with session.begin_nested():
            resolved_sig = (target_signature or "").strip()
            linked_record_query = select(ProbeRecord).where(
                ProbeRecord.space_id == space_id, ProbeRecord.op_slug == op_slug
            )
            if probe_id is not None:
                linked_record_query = linked_record_query.where(
                    ProbeRecord.id == probe_id
                )
            else:
                cutoff = _utcnow() - timedelta(minutes=IN_FLIGHT_TTL_MINUTES)
                author = (actor_name or "")[:80]
                linked_record_query = linked_record_query.where(
                    ProbeRecord.probe_kind == "hidden_score",
                    ProbeRecord.status.in_(("reserved", "running")),
                    ProbeRecord.created_at >= cutoff,
                    _probe_environment_matches(normalize_environment(environment)),
                )
                if resolved_sig:
                    linked_record_query = linked_record_query.where(
                        ProbeRecord.target_signature
                        == normalize_signature("hidden_score", resolved_sig)
                    )
                else:
                    linked_record_query = linked_record_query.where(
                        ProbeRecord.author_name == author
                    )
                linked_record_query = linked_record_query.order_by(
                    (ProbeRecord.author_name == author).desc(),
                    ProbeRecord.created_at.desc(),
                    ProbeRecord.id.desc(),
                ).limit(1)
            linked_record = session.scalar(linked_record_query.with_for_update())
            if probe_id is not None and linked_record is None:
                raise ApiError(404, "PROBE_NOT_FOUND", "本题的探针记录不存在")
            if linked_record is not None and linked_record.status not in {
                "reserved",
                "running",
            }:
                return {"probe": _serialize_record(linked_record), "facts": []}

            sig = (
                resolved_sig
                or f"judge_probe:{submission_id or run_id or _utcnow().isoformat()}"
            )
            stored_environment = environment
            if linked_record is not None and stored_environment is None:
                payload = (linked_record.raw_metrics_json or {}).get(
                    "_scope_environment_payload"
                )
                if isinstance(payload, dict):
                    stored_environment = payload
            conclusion_parts: list[str] = []
            if total_attempts is not None:
                conclusion_parts.append(f"{total_attempts} 次探针采样汇总")
            if score is not None:
                conclusion_parts.append(f"探针得分 {score:.2f}")
            if est_hid is not None:
                conclusion_parts.append(f"隐藏估算 {est_hid:.2f}")
            if hv is not None:
                conclusion_parts.append(f"h/v={hv:.3f}")
            if hypothesis:
                conclusion_parts.append(f"假设：{hypothesis[:180]}")
            passed = (status or "").strip().lower() in {"pass", "accepted"}
            effective_pass_count = (
                int(pass_count)
                if pass_count is not None
                else (1 if passed and score is not None else 0)
            )
            result = complete_probe(
                session,
                space_id,
                probe_id=linked_record.id if linked_record is not None else None,
                op_slug=op_slug,
                probe_kind=None if linked_record is not None else "hidden_score",
                target_signature=None if linked_record is not None else sig,
                hypothesis=hypothesis,
                status="completed" if passed else "failed",
                submission_id=submission_id,
                score=score,
                vis_times=vis_times,
                est_hid=est_hid,
                raw_metrics={
                    "hv": hv,
                    "judge_status": status,
                    "pass_count": effective_pass_count,
                    **(
                        {"vis_score": round(float(vis_score), 4)}
                        if vis_score is not None and math.isfinite(float(vis_score))
                        else {}
                    ),
                },
                conclusion=" · ".join(conclusion_parts),
                actor_name=actor_name,
                is_maintainer=True,
                environment=stored_environment,
                run_id=run_id,
                total_attempts=total_attempts,
            )
            return result
    except ApiError:
        logger.exception("Failed to sync judge probe submission into probe ledger")
        raise
    except Exception as exc:
        logger.exception("Failed to sync judge probe submission into probe ledger")
        raise ApiError(
            502,
            "PROBE_JUDGE_SYNC_FAILED",
            "Judge 探针结果回流失败，请稍后重试",
            retryable=True,
        ) from exc


def create_probe_fact(
    session: Session,
    space_id: UUID,
    *,
    op_slug: str,
    fact_text: str,
    category: str = "general",
    target_signature: str = "",
    confidence: str = "high",
    status: str = "verified",
    actor_name: str = "队长",
) -> dict[str, Any]:
    clean_op = (op_slug or "").strip()
    clean_text = (fact_text or "").strip()
    if not clean_op or not clean_text:
        raise ApiError(422, "INVALID_PROBE_FACT", "题目与探针事实内容不能为空")
    conf = confidence if confidence in VALID_FACT_CONFIDENCE else "high"
    st = status if status in VALID_FACT_STATUS else "verified"
    sig = (
        re.sub(r"\s+", " ", target_signature.strip().lower())[:150]
        if target_signature
        else ""
    )
    fact = ProbeFact(
        space_id=space_id,
        op_slug=clean_op,
        target_signature=sig,
        category=(category or "general").strip()[:32],
        fact_text=clean_text[:600],
        confidence=conf,
        status=st,
        created_by=(actor_name or "队长").strip()[:80],
    )
    session.add(fact)
    session.flush()
    emit_activity(
        session,
        space_id=space_id,
        op_slug=clean_op,
        actor_name=fact.created_by,
        kind="probe.fact_added",
        severity="info",
        summary=f"新增共享探针事实 {clean_op}：{clean_text[:80]}",
        payload={"fact_id": str(fact.id), "op_slug": clean_op},
    )
    return _serialize_fact(fact)


def update_probe_fact(
    session: Session,
    space_id: UUID,
    fact_id: UUID,
    *,
    status: str | None = None,
    fact_text: str | None = None,
    confidence: str | None = None,
    actor_name: str = "队长",
) -> dict[str, Any]:
    fact = session.scalar(
        select(ProbeFact).where(ProbeFact.space_id == space_id, ProbeFact.id == fact_id)
    )
    if fact is None:
        raise ApiError(404, "PROBE_FACT_NOT_FOUND", "探针事实不存在")
    if status is not None:
        if status not in VALID_FACT_STATUS:
            raise ApiError(422, "INVALID_FACT_STATUS", f"不支持的状态 '{status}'")
        fact.status = status
    if fact_text is not None and fact_text.strip():
        fact.fact_text = fact_text.strip()[:600]
    if confidence is not None:
        if confidence not in VALID_FACT_CONFIDENCE:
            raise ApiError(
                422, "INVALID_FACT_CONFIDENCE", f"不支持的置信度 '{confidence}'"
            )
        fact.confidence = confidence
    fact.updated_at = _utcnow()
    session.flush()
    return _serialize_fact(fact)


def get_op_probe_context(
    session: Session, space_id: UUID, op_slug: str, *, max_facts: int = 12
) -> dict[str, Any]:
    """Compact shared probe facts & counts for MCP injection and Commander brief."""
    facts = list(
        session.scalars(
            select(ProbeFact)
            .where(
                ProbeFact.space_id == space_id,
                ProbeFact.op_slug == op_slug,
                ProbeFact.status.in_(("pinned", "verified")),
                (
                    ProbeFact.probe_record_id.is_(None)
                    | ProbeFact.probe_record_id.in_(
                        select(ProbeRecord.id).where(
                            ProbeRecord.space_id == space_id,
                            ProbeRecord.op_slug == op_slug,
                            *_reusable_probe_conditions(),
                        )
                    )
                ),
            )
            .order_by(ProbeFact.status.asc(), ProbeFact.created_at.desc())
            .limit(max_facts)
        ).all()
    )
    cutoff = _utcnow() - timedelta(minutes=IN_FLIGHT_TTL_MINUTES)
    active_records = list(
        session.scalars(
            select(ProbeRecord)
            .where(
                ProbeRecord.space_id == space_id,
                ProbeRecord.op_slug == op_slug,
                ProbeRecord.status.in_(("reserved", "running")),
                ProbeRecord.created_at >= cutoff,
            )
            .order_by(ProbeRecord.created_at.desc(), ProbeRecord.id.desc())
            .limit(10)
        ).all()
    )
    probe_count = session.scalar(
        select(func.count())
        .select_from(ProbeRecord)
        .where(ProbeRecord.space_id == space_id, ProbeRecord.op_slug == op_slug)
    )
    in_flight = [
        {
            "id": str(r.id),
            "target_signature": r.target_signature,
            "author_name": r.author_name,
            "status": r.status,
        }
        for r in active_records
    ]
    return {
        "probe_count": probe_count or 0,
        "in_flight_probes": in_flight,
        "probe_facts": [
            {
                "id": str(f.id),
                "category": f.category,
                "target_signature": f.target_signature,
                "fact_text": f.fact_text,
                "confidence": f.confidence,
                "pinned": f.status == "pinned",
            }
            for f in facts
        ],
    }
