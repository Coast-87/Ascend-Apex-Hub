"""Unified Probe Ledger, Anti-Duplicate Reservation, Noise Tagging, and Shared Facts.

No hard per-op probe count limit is enforced by default; instead, every probe is
deduplicated by canonical `(op_slug, target_signature)`, in-flight probes are shared
across teammates/agents, and all distilled facts are automatically injected into
subsequent worker sessions and commander briefs so no probe is ever wasted.
"""

from __future__ import annotations

import logging
import math
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.platform.events import emit_activity
from app.platform.models import ProbeFact, ProbeRecord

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


def _serialize_record(rec: ProbeRecord) -> dict[str, Any]:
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
        "score": rec.score,
        "vis_times": rec.vis_times_json,
        "est_hid": rec.est_hid,
        "node_noise_tag": rec.node_noise_tag,
        "is_noise_only": bool(rec.is_noise_only),
        "raw_metrics": dict(rec.raw_metrics_json or {}),
        "conclusion": rec.conclusion,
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
            rec_stmt.order_by(ProbeRecord.created_at.desc()).limit(
                max(1, min(limit, 200))
            )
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
) -> dict[str, Any]:
    """Reserve a probe before submitting; intercepts duplicates, in-flight collisions, and banned hypotheses."""
    clean_op = (op_slug or "").strip()
    if not clean_op:
        raise ApiError(422, "INVALID_OP_SLUG", "题目 op_slug 不能为空")
    kind = (probe_kind or "hidden_score").strip()
    if kind not in VALID_PROBE_KINDS:
        kind = "custom"
    sig = normalize_signature(kind, target_signature)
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

    # Serialize concurrent reservations for the same (space, op, signature)
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
        {"lock_key": f"probe:{space_id}:{clean_op}:{sig}"},
    )
    cutoff = _utcnow() - timedelta(minutes=IN_FLIGHT_TTL_MINUTES)
    # Expire stale in-flight reservations for this signature
    stale_recs = list(
        session.scalars(
            select(ProbeRecord).where(
                ProbeRecord.space_id == space_id,
                ProbeRecord.op_slug == clean_op,
                ProbeRecord.target_signature == sig,
                ProbeRecord.status.in_(("reserved", "running")),
                ProbeRecord.created_at < cutoff,
            )
        ).all()
    )
    for sr in stale_recs:
        sr.status = "cancelled"
        sr.updated_at = _utcnow()
    if stale_recs:
        session.flush()

    if not force:
        existing_facts = list(
            session.scalars(
                select(ProbeFact)
                .where(
                    ProbeFact.space_id == space_id,
                    ProbeFact.op_slug == clean_op,
                    ProbeFact.target_signature == sig,
                    ProbeFact.status.in_(("verified", "pinned")),
                )
                .order_by(ProbeFact.created_at.desc())
                .limit(10)
            ).all()
        )
        completed_rec = session.scalar(
            select(ProbeRecord)
            .where(
                ProbeRecord.space_id == space_id,
                ProbeRecord.op_slug == clean_op,
                ProbeRecord.target_signature == sig,
                ProbeRecord.status == "completed",
            )
            .order_by(ProbeRecord.created_at.desc())
            .limit(1)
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
                ProbeRecord.space_id == space_id,
                ProbeRecord.op_slug == clean_op,
                ProbeRecord.target_signature == sig,
                ProbeRecord.status.in_(("reserved", "running")),
                ProbeRecord.created_at >= cutoff,
            )
            .order_by(ProbeRecord.created_at.desc())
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
        raw_metrics_json={"_work_order": wo_meta} if wo_meta else {},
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
        ProbeRecord.status == "completed",
        ProbeRecord.score.is_not(None),
    )
    if exclude_id is not None:
        recent_stmt = recent_stmt.where(ProbeRecord.id != exclude_id)
    recent = session.scalar(
        recent_stmt.order_by(ProbeRecord.created_at.desc()).limit(1)
    )
    if recent is None or recent.score is None:
        return False
    return abs(float(score) - float(recent.score)) <= spread


def complete_probe(
    session: Session,
    space_id: UUID,
    *,
    probe_id: UUID | None = None,
    op_slug: str | None = None,
    probe_kind: str = "hidden_score",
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
        if rec.status in {"completed", "failed", "cancelled"} and not is_maintainer:
            raise ApiError(409, "PROBE_ALREADY_FINALIZED", "该探针记录已终结，无法覆写")
    else:
        clean_op = (op_slug or "").strip()
        if not clean_op:
            raise ApiError(422, "INVALID_OP_SLUG", "缺少 op_slug")
        kind = probe_kind if probe_kind in VALID_PROBE_KINDS else "custom"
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
                ProbeRecord.target_signature == sig,
                ProbeRecord.status.in_(("reserved", "running")),
            )
            .order_by(ProbeRecord.created_at.desc())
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
            )
            session.add(rec)

    # Detect noise BEFORE mutating status so autoflush never compares against itself
    noise_flag = (
        _detect_noise_only(session, space_id, rec.op_slug, score, exclude_id=rec.id)
        if score is not None
        else False
    )
    rec.status = st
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
    if raw_metrics is not None:
        merged = dict(rec.raw_metrics_json or {})
        for mk, mv in raw_metrics.items():
            if not str(mk).startswith("_"):
                merged[mk] = mv
        rec.raw_metrics_json = merged
    if conclusion:
        rec.conclusion = conclusion.strip()[:600]
    rec.updated_at = _utcnow()
    session.flush()

    created_facts: list[ProbeFact] = []
    fact_inputs = list(facts or [])[:20]
    if not fact_inputs and st == "completed" and rec.conclusion:
        fact_inputs.append(
            {
                "category": rec.probe_kind,
                "fact_text": rec.conclusion,
                "confidence": "medium" if rec.is_noise_only else "high",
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
) -> None:
    """Auto-sync completed probe judge submissions into the unified probe ledger (savepoint-isolated)."""
    try:
        with session.begin_nested():
            resolved_probe_id = probe_id
            resolved_sig = (target_signature or "").strip()
            if resolved_probe_id is None and not resolved_sig:
                # Match an active reserved probe for same op & author (within 45m) so reservations close cleanly
                cutoff = _utcnow() - timedelta(minutes=45)
                cand = session.scalar(
                    select(ProbeRecord)
                    .where(
                        ProbeRecord.space_id == space_id,
                        ProbeRecord.op_slug == op_slug,
                        ProbeRecord.status.in_(("reserved", "running")),
                        ProbeRecord.created_at >= cutoff,
                        ProbeRecord.author_name == (actor_name or "")[:80],
                    )
                    .order_by(ProbeRecord.created_at.desc())
                    .limit(1)
                )
                if cand is not None:
                    resolved_probe_id = cand.id
                    resolved_sig = cand.target_signature
            sig = (
                resolved_sig
                or f"judge_probe:{submission_id or _utcnow().strftime('%Y%m%d%H%M%S')}"
            )
            conclusion_parts: list[str] = []
            if score is not None:
                conclusion_parts.append(f"探针得分 {score:.2f}")
            if est_hid is not None:
                conclusion_parts.append(f"隐藏估算 {est_hid:.2f}")
            if hv is not None:
                conclusion_parts.append(f"h/v={hv:.3f}")
            if hypothesis:
                conclusion_parts.append(f"假设：{hypothesis[:180]}")
            passed = (status or "").strip().lower() == "pass"
            complete_probe(
                session,
                space_id,
                probe_id=resolved_probe_id,
                op_slug=op_slug,
                probe_kind="hidden_score",
                target_signature=sig,
                hypothesis=hypothesis,
                status="completed" if passed else "failed",
                submission_id=submission_id,
                score=score,
                vis_times=vis_times,
                est_hid=est_hid,
                raw_metrics={"hv": hv, "judge_status": status},
                conclusion=" · ".join(conclusion_parts),
                actor_name=actor_name,
                is_maintainer=True,
            )
    except Exception:
        logger.exception("Failed to sync judge probe submission into probe ledger")
        return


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
            )
            .order_by(ProbeFact.status.asc(), ProbeFact.created_at.desc())
            .limit(max_facts)
        ).all()
    )
    recent_records = list(
        session.scalars(
            select(ProbeRecord)
            .where(
                ProbeRecord.space_id == space_id,
                ProbeRecord.op_slug == op_slug,
            )
            .order_by(ProbeRecord.created_at.desc())
            .limit(10)
        ).all()
    )
    cutoff = _utcnow() - timedelta(minutes=IN_FLIGHT_TTL_MINUTES)
    in_flight = [
        {
            "id": str(r.id),
            "target_signature": r.target_signature,
            "author_name": r.author_name,
            "status": r.status,
        }
        for r in recent_records
        if r.status in {"reserved", "running"}
        and r.created_at is not None
        and r.created_at >= cutoff
    ]
    return {
        "probe_count": len(recent_records),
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
