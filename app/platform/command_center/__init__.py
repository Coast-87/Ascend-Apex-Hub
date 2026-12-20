"""Command Center core.

This module is the narrow seam between the global commander, per-op supervisors,
probe executors and the user-facing dialogue. It owns scoped reports, executable
task lifecycles, agent presence and context assembly. Slow model calls remain
outside this module.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.platform.models import (
    BucketLease,
    CommandCenterAgentPresence,
    CommandCenterMessage,
    CommandCenterReport,
    CommandCenterTask,
    CommandCenterTaskEvent,
    CommandCenterThread,
    OpBucket,
    OpConfig,
    OpState,
)

TASK_STATUSES = frozenset(
    {
        "proposed",
        "queued",
        "acknowledged",
        "running",
        "waiting_evidence",
        "verified",
        "failed",
        "blocked",
        "superseded",
        "expired",
        "cancelled",
    }
)
ACTIVE_TASK_STATUSES = frozenset(
    {"proposed", "queued", "acknowledged", "running", "waiting_evidence"}
)
PRESENCE_STATUSES = frozenset(
    {
        "idle",
        "observing",
        "summarizing",
        "planning",
        "waiting_probe",
        "waiting_eval",
        "reporting",
        "blocked",
        "offline",
        "stale",
    }
)
_TRANSITIONS: dict[str, frozenset[str]] = {
    "proposed": frozenset({"queued", "cancelled", "expired", "blocked"}),
    "queued": frozenset({"acknowledged", "cancelled", "expired", "blocked"}),
    "acknowledged": frozenset(
        {"running", "waiting_evidence", "failed", "cancelled", "blocked", "expired"}
    ),
    "running": frozenset(
        {"waiting_evidence", "verified", "failed", "blocked", "cancelled"}
    ),
    "waiting_evidence": frozenset(
        {"running", "verified", "failed", "blocked", "expired", "cancelled"}
    ),
    "failed": frozenset({"queued", "superseded", "cancelled"}),
    "blocked": frozenset({"queued", "cancelled", "superseded"}),
    "verified": frozenset(),
    "superseded": frozenset(),
    "expired": frozenset(),
    "cancelled": frozenset(),
}


def _now() -> datetime:
    return datetime.now(UTC)


def _clean(value: Any, limit: int = 1000) -> str:
    return str(value or "").strip()[:limit]


def _parse_time(value: datetime | str | None) -> datetime | None:
    if value is None or isinstance(value, datetime):
        return value
    raw = _clean(value, 80)
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ApiError(
            422, "INVALID_EXPIRES_AT", "expires_at 必须是 ISO-8601 时间"
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _release_metadata(session: Session, space_id: UUID) -> tuple[int, int, bool]:
    try:
        from app.publisher.service import get_head

        head = get_head(session, space_id)
        return int(head.head_seq or 0), int(head.invalidation_epoch or 0), True
    except Exception:
        return 0, 0, False


def _scope_guard(
    *,
    op_slug: str | None,
    focus_op_slug: str | None = None,
    scope_policy: str = "STRICT_OP",
    allow_cross_op: bool = False,
) -> None:
    """Enforce explicit user focus before a task can cross to another op."""
    focus = _clean(focus_op_slug, 80)
    target = _clean(op_slug, 80)
    if (
        scope_policy.upper() == "STRICT_OP"
        and focus
        and target
        and focus != target
        and not allow_cross_op
    ):
        raise ApiError(
            409,
            "COMMAND_SCOPE_VIOLATION",
            f"当前对话已锁定 {focus}，不能创建或改派到 {target} 的任务",
        )


def _serialize_report(row: CommandCenterReport) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "scope_type": row.scope_type,
        "op_slug": row.op_slug,
        "source_role": row.source_role,
        "source_agent_id": row.source_agent_id,
        "report_kind": row.report_kind,
        "summary": row.summary,
        "facts": list(row.facts_json or []),
        "evidence_refs": list(row.evidence_refs_json or []),
        "confidence": row.confidence,
        "priority": row.priority,
        "consumed_at": row.consumed_at.isoformat() if row.consumed_at else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


def _serialize_task(row: CommandCenterTask) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "op_slug": row.op_slug,
        "bucket_key": row.bucket_key,
        "parent_task_id": str(row.parent_task_id) if row.parent_task_id else None,
        "source_report_id": str(row.source_report_id) if row.source_report_id else None,
        "task_kind": row.task_kind,
        "title": row.title,
        "goal": row.goal,
        "hypothesis": row.hypothesis,
        "target_path": row.target_path,
        "mechanism_tags": list(row.mechanism_tags_json or []),
        "expected_signal": row.expected_signal,
        "abort_rule": row.abort_rule,
        "evidence_required": list(row.evidence_required_json or []),
        "target_agent_id": row.target_agent_id,
        "priority": row.priority,
        "approval_status": row.approval_status,
        "status": row.status,
        "result": dict(row.result_json or {}),
        "verification": dict(row.verification_json or {}),
        "created_by": row.created_by,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "acknowledged_at": row.acknowledged_at.isoformat()
        if row.acknowledged_at
        else None,
        "started_at": row.started_at.isoformat() if row.started_at else None,
        "completed_at": row.completed_at.isoformat() if row.completed_at else None,
        "expires_at": row.expires_at.isoformat() if row.expires_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def _serialize_presence(row: CommandCenterAgentPresence) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "agent_id": row.agent_id,
        "role": row.role,
        "op_slug": row.op_slug,
        "status": row.status,
        "current_task_id": str(row.current_task_id) if row.current_task_id else None,
        "last_heartbeat_at": row.last_heartbeat_at.isoformat()
        if row.last_heartbeat_at
        else None,
        "last_report": row.last_report,
        "blocked_reason": row.blocked_reason,
        "metadata": dict(row.metadata_json or {}),
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def _serialize_thread(row: CommandCenterThread) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "mode": row.mode,
        "scope_policy": (row.summary_json or {}).get(
            "scope_policy", "STRICT_OP" if row.mode == "focused_op" else "GLOBAL"
        ),
        "focus_op_slug": row.focus_op_slug,
        "title": row.title,
        "status": row.status,
        "summary": dict(row.summary_json or {}),
        "created_by": row.created_by,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def _record_task_event(
    session: Session,
    task: CommandCenterTask,
    *,
    previous: str | None,
    actor_id: str,
    reason: str,
    payload: dict[str, Any] | None = None,
) -> None:
    session.add(
        CommandCenterTaskEvent(
            space_id=task.space_id,
            task_id=task.id,
            from_status=previous,
            to_status=task.status,
            actor_id=_clean(actor_id, 120),
            reason=_clean(reason, 600),
            payload_json=dict(payload or {}),
        )
    )


def _set_presence(
    session: Session,
    space_id: UUID,
    *,
    agent_id: str,
    role: str,
    op_slug: str | None = None,
    status: str = "idle",
    current_task_id: UUID | None = None,
    last_report: str = "",
    blocked_reason: str = "",
    metadata: dict[str, Any] | None = None,
) -> CommandCenterAgentPresence:
    if status not in PRESENCE_STATUSES:
        raise ApiError(422, "INVALID_AGENT_STATUS", f"不支持的 Agent 状态 {status}")
    clean_agent = _clean(agent_id, 120)
    row = session.scalar(
        select(CommandCenterAgentPresence)
        .where(
            CommandCenterAgentPresence.space_id == space_id,
            CommandCenterAgentPresence.agent_id == clean_agent,
        )
        .with_for_update()
    )
    if row is None:
        row = CommandCenterAgentPresence(
            space_id=space_id,
            agent_id=clean_agent,
            role=_clean(role, 32),
        )
        session.add(row)
    row.role = _clean(role, 32) or row.role
    row.op_slug = _clean(op_slug, 80) or None
    row.status = status
    row.current_task_id = current_task_id
    row.last_heartbeat_at = _now()
    if last_report:
        row.last_report = _clean(last_report, 1000)
    row.blocked_reason = _clean(blocked_reason, 500)
    if metadata is not None:
        row.metadata_json = dict(metadata)
    row.updated_at = _now()
    session.flush()
    return row


def ingest_report(
    session: Session,
    space_id: UUID,
    *,
    source_role: str,
    summary: str,
    op_slug: str | None = None,
    source_agent_id: str = "",
    report_kind: str = "status",
    facts: list[Any] | None = None,
    evidence_refs: list[Any] | None = None,
    confidence: str = "medium",
    priority: int = 50,
    agent_status: str | None = None,
    blocked_reason: str = "",
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Persist a bounded report and refresh the emitting agent's presence."""
    scope = "op" if _clean(op_slug, 80) else "global"
    if confidence not in {"low", "medium", "high"}:
        raise ApiError(
            422, "INVALID_REPORT_CONFIDENCE", "报告置信度必须是 low、medium 或 high"
        )
    row = CommandCenterReport(
        space_id=space_id,
        scope_type=scope,
        op_slug=_clean(op_slug, 80) or None,
        source_role=_clean(source_role, 32) or "unknown",
        source_agent_id=_clean(source_agent_id, 120),
        report_kind=_clean(report_kind, 40) or "status",
        summary=_clean(summary, 1000),
        facts_json=list(facts or [])[:32],
        evidence_refs_json=list(evidence_refs or [])[:32],
        confidence=confidence,
        priority=max(0, min(int(priority), 200)),
    )
    session.add(row)
    session.flush()
    if source_agent_id:
        _set_presence(
            session,
            space_id,
            agent_id=source_agent_id,
            role=source_role,
            op_slug=op_slug,
            status=agent_status or "reporting",
            last_report=summary,
            blocked_reason=blocked_reason,
            metadata=metadata,
        )
    return _serialize_report(row)


def create_task(
    session: Session,
    space_id: UUID,
    *,
    op_slug: str,
    task_kind: str,
    title: str,
    goal: str = "",
    hypothesis: str = "",
    bucket_key: str | None = None,
    parent_task_id: UUID | None = None,
    source_report_id: UUID | None = None,
    target_path: str = "",
    mechanism_tags: list[str] | None = None,
    expected_signal: str = "",
    abort_rule: str = "",
    evidence_required: list[Any] | None = None,
    target_agent_id: str = "",
    priority: int = 50,
    approval_status: str = "not_required",
    status: str = "queued",
    created_by: str = "commander",
    focus_op_slug: str | None = None,
    scope_policy: str = "STRICT_OP",
    allow_cross_op: bool = False,
    expires_at: datetime | str | None = None,
    target_agent: str | None = None,
    actor_name: str | None = None,
    requested_op_slug: str | None = None,
) -> dict[str, Any]:
    """Create one executable, explicitly scoped task."""
    clean_op = _clean(op_slug, 80)
    if not clean_op:
        raise ApiError(422, "INVALID_TASK_SCOPE", "任务必须指定 op_slug")
    effective_focus = focus_op_slug or requested_op_slug
    _scope_guard(
        op_slug=clean_op,
        focus_op_slug=effective_focus,
        scope_policy=scope_policy,
        allow_cross_op=allow_cross_op,
    )
    if status not in TASK_STATUSES:
        raise ApiError(422, "INVALID_TASK_STATUS", f"不支持的任务状态 {status}")
    if approval_status not in {"not_required", "pending", "approved", "rejected"}:
        raise ApiError(422, "INVALID_APPROVAL_STATUS", "不支持的审批状态")
    if parent_task_id is not None:
        parent = session.scalar(
            select(CommandCenterTask).where(
                CommandCenterTask.space_id == space_id,
                CommandCenterTask.id == parent_task_id,
            )
        )
        if parent is None:
            raise ApiError(404, "PARENT_TASK_NOT_FOUND", "父任务不存在")
        if parent.op_slug != clean_op:
            raise ApiError(
                409, "COMMAND_SCOPE_VIOLATION", "父任务与新任务不属于同一道题"
            )
    if source_report_id is not None:
        report = session.scalar(
            select(CommandCenterReport).where(
                CommandCenterReport.space_id == space_id,
                CommandCenterReport.id == source_report_id,
            )
        )
        if report is None:
            raise ApiError(404, "SOURCE_REPORT_NOT_FOUND", "来源报告不存在")
        if report.op_slug and report.op_slug != clean_op:
            raise ApiError(
                409, "COMMAND_SCOPE_VIOLATION", "来源报告与任务不属于同一道题"
            )
    row = CommandCenterTask(
        space_id=space_id,
        op_slug=clean_op,
        bucket_key=_clean(bucket_key, 80) or None,
        parent_task_id=parent_task_id,
        source_report_id=source_report_id,
        task_kind=_clean(task_kind, 40) or "work",
        title=_clean(title, 200),
        goal=_clean(goal, 4000),
        hypothesis=_clean(hypothesis, 600),
        target_path=_clean(target_path, 200),
        mechanism_tags_json=[
            _clean(x, 40).lower() for x in (mechanism_tags or []) if _clean(x, 40)
        ][:12],
        expected_signal=_clean(expected_signal, 500),
        abort_rule=_clean(abort_rule, 500),
        evidence_required_json=list(evidence_required or [])[:32],
        target_agent_id=_clean(target_agent_id or target_agent, 120),
        priority=max(0, min(int(priority), 200)),
        approval_status=approval_status,
        status=status,
        created_by=_clean(actor_name or created_by, 120),
        expires_at=_parse_time(expires_at),
    )
    session.add(row)
    session.flush()
    _record_task_event(
        session, row, previous=None, actor_id=created_by, reason="任务创建"
    )
    if target_agent_id:
        _set_presence(
            session,
            space_id,
            agent_id=target_agent_id,
            role="worker",
            op_slug=clean_op,
            status="planning" if status in {"proposed", "queued"} else "observing",
            current_task_id=row.id,
        )
    return _serialize_task(row)


def _load_task(session: Session, space_id: UUID, task_id: UUID) -> CommandCenterTask:
    row = session.scalar(
        select(CommandCenterTask)
        .where(CommandCenterTask.space_id == space_id, CommandCenterTask.id == task_id)
        .with_for_update()
    )
    if row is None:
        raise ApiError(404, "TASK_NOT_FOUND", "任务不存在")
    return row


def _transition_task(
    session: Session,
    task: CommandCenterTask,
    target: str,
    *,
    actor_id: str,
    reason: str,
    payload: dict[str, Any] | None = None,
) -> None:
    previous = task.status
    if target not in TASK_STATUSES:
        raise ApiError(422, "INVALID_TASK_STATUS", f"不支持的任务状态 {target}")
    if target != previous and target not in _TRANSITIONS.get(previous, frozenset()):
        raise ApiError(
            409, "INVALID_TASK_TRANSITION", f"任务不能从 {previous} 转为 {target}"
        )
    if target == previous:
        return
    task.status = target
    now = _now()
    if target == "acknowledged":
        task.acknowledged_at = now
    elif target == "running":
        task.started_at = task.started_at or now
    elif target in {"verified", "failed", "cancelled", "expired", "superseded"}:
        task.completed_at = now
    task.updated_at = now
    _record_task_event(
        session,
        task,
        previous=previous,
        actor_id=actor_id,
        reason=reason,
        payload=payload,
    )


def ack_task(
    session: Session,
    space_id: UUID,
    task_id: UUID,
    *,
    agent_id: str,
    note: str = "",
    op_slug: str | None = None,
    focus_op_slug: str | None = None,
) -> dict[str, Any]:
    task = _load_task(session, space_id, task_id)
    if op_slug and task.op_slug != _clean(op_slug, 80):
        raise ApiError(409, "COMMAND_SCOPE_VIOLATION", "任务不属于请求的题目")
    _scope_guard(op_slug=task.op_slug, focus_op_slug=focus_op_slug)
    if task.target_agent_id and task.target_agent_id != _clean(agent_id, 120):
        raise ApiError(403, "TASK_AGENT_MISMATCH", "该任务已绑定其他 Agent")
    task.target_agent_id = _clean(agent_id, 120)
    if task.status in {"proposed", "queued"}:
        _transition_task(
            session, task, "acknowledged", actor_id=agent_id, reason="Agent 接受任务"
        )
    _set_presence(
        session,
        space_id,
        agent_id=agent_id,
        role="supervisor" if agent_id.startswith("supervisor-") else "worker",
        op_slug=task.op_slug,
        status="observing",
        current_task_id=task.id,
        last_report=note,
    )
    session.flush()
    return _serialize_task(task)


def report_task_result(
    session: Session,
    space_id: UUID,
    task_id: UUID,
    *,
    result: dict[str, Any] | None = None,
    status: str = "waiting_evidence",
    agent_id: str = "",
    op_slug: str | None = None,
    summary: str = "",
    evidence_refs: list[str] | None = None,
    metrics: dict[str, Any] | None = None,
    failure_reason: str = "",
) -> dict[str, Any]:
    task = _load_task(session, space_id, task_id)
    if op_slug and task.op_slug != _clean(op_slug, 80):
        raise ApiError(409, "COMMAND_SCOPE_VIOLATION", "任务不属于请求的题目")
    if (
        agent_id
        and task.target_agent_id
        and task.target_agent_id != _clean(agent_id, 120)
    ):
        raise ApiError(403, "TASK_AGENT_MISMATCH", "该任务已绑定其他 Agent")
    if agent_id and not task.target_agent_id:
        task.target_agent_id = _clean(agent_id, 120)
    task.result_json = dict(result or {})
    if evidence_refs:
        task.result_json["evidence_refs"] = list(evidence_refs)[:30]
    if metrics:
        task.result_json["metrics"] = dict(metrics)
    if failure_reason:
        task.result_json["failure_reason"] = _clean(failure_reason, 1000)
    if summary:
        task.result_json["summary"] = _clean(summary, 1000)
    if status not in {"running", "waiting_evidence", "failed", "blocked"}:
        raise ApiError(
            422,
            "INVALID_RESULT_STATUS",
            "结果状态必须是 running、waiting_evidence、failed 或 blocked",
        )
    # A result report is also the first execution heartbeat in practice.  The
    # API intentionally defaults to ``waiting_evidence`` because supervisors
    # often return after the probe has finished.  Move acknowledged work
    # through ``running`` first so that this common path records a valid
    # lifecycle and sets ``started_at``.
    if task.status == "acknowledged" and status in {
        "running",
        "waiting_evidence",
        "failed",
        "blocked",
    }:
        _transition_task(
            session,
            task,
            "running",
            actor_id=agent_id or "agent",
            reason="Agent 开始执行",
        )
    if status != task.status:
        _transition_task(
            session,
            task,
            status,
            actor_id=agent_id or "agent",
            reason="Agent 回报任务结果",
            payload=dict(result or {}),
        )
    if agent_id:
        presence_status = (
            "waiting_probe"
            if status == "waiting_evidence"
            else ("blocked" if status == "blocked" else "reporting")
        )
        _set_presence(
            session,
            space_id,
            agent_id=agent_id,
            role="supervisor" if agent_id.startswith("supervisor-") else "worker",
            op_slug=task.op_slug,
            status=presence_status,
            current_task_id=task.id,
            last_report=summary or str((result or {}).get("summary") or ""),
        )
    session.flush()
    return _serialize_task(task)


def verify_task(
    session: Session,
    space_id: UUID,
    task_id: UUID,
    *,
    passed: bool | None = None,
    verified: bool | None = None,
    verification: dict[str, Any] | None = None,
    actor_id: str = "verifier",
    reason: str = "",
    op_slug: str | None = None,
    summary: str = "",
    evidence_refs: list[str] | None = None,
    actor_name: str | None = None,
) -> dict[str, Any]:
    if passed is None:
        passed = bool(verified)
    task = _load_task(session, space_id, task_id)
    if op_slug and task.op_slug != _clean(op_slug, 80):
        raise ApiError(409, "COMMAND_SCOPE_VIOLATION", "任务不属于请求的题目")
    if task.status not in {"running", "waiting_evidence"}:
        raise ApiError(
            409, "TASK_NOT_VERIFIABLE", f"任务当前状态 {task.status} 不能验收"
        )
    task.verification_json = dict(verification or {})
    if summary:
        task.verification_json["summary"] = _clean(summary, 2000)
    if evidence_refs:
        task.verification_json["evidence_refs"] = list(evidence_refs)[:30]
    if actor_name:
        actor_id = actor_name
    task.verification_json.update(
        {
            "passed": bool(passed),
            "verified_by": _clean(actor_id, 120),
            "verified_at": _now().isoformat(),
        }
    )
    target = "verified" if passed else "failed"
    _transition_task(
        session,
        task,
        target,
        actor_id=actor_id,
        reason=reason or ("验收通过" if passed else "验收失败"),
        payload=dict(verification or {}),
    )
    session.flush()
    return _serialize_task(task)


def review_task(
    session: Session,
    space_id: UUID,
    task_id: UUID,
    *,
    approved: bool,
    actor_id: str = "user",
    reason: str = "",
    op_slug: str | None = None,
) -> dict[str, Any]:
    """Approve or reject a proposed command-center task before execution."""
    task = _load_task(session, space_id, task_id)
    if op_slug and task.op_slug != _clean(op_slug, 80):
        raise ApiError(409, "COMMAND_SCOPE_VIOLATION", "任务不属于请求的题目")
    if task.status != "proposed" or task.approval_status not in {
        "pending",
        "not_required",
    }:
        raise ApiError(
            409,
            "TASK_NOT_REVIEWABLE",
            f"任务当前状态 {task.status}/{task.approval_status} 不能审批",
        )
    if approved:
        task.approval_status = "approved"
        _transition_task(
            session,
            task,
            "queued",
            actor_id=actor_id,
            reason=reason or "用户批准总指挥任务",
        )
    else:
        task.approval_status = "rejected"
        _transition_task(
            session,
            task,
            "cancelled",
            actor_id=actor_id,
            reason=reason or "用户驳回总指挥任务",
        )
    session.flush()
    return _serialize_task(task)


def list_tasks(
    session: Session,
    space_id: UUID,
    *,
    op_slug: str | None = None,
    status: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    stmt = select(CommandCenterTask).where(CommandCenterTask.space_id == space_id)
    if op_slug:
        stmt = stmt.where(CommandCenterTask.op_slug == _clean(op_slug, 80))
    if status:
        stmt = stmt.where(CommandCenterTask.status == status)
    rows = list(
        session.scalars(
            stmt.order_by(
                CommandCenterTask.priority.desc(), CommandCenterTask.created_at.desc()
            ).limit(max(1, min(limit, 200)))
        ).all()
    )
    return [_serialize_task(r) for r in rows]


def get_task(session: Session, space_id: UUID, task_id: UUID) -> dict[str, Any]:
    row = session.scalar(
        select(CommandCenterTask).where(
            CommandCenterTask.space_id == space_id, CommandCenterTask.id == task_id
        )
    )
    if row is None:
        raise ApiError(404, "TASK_NOT_FOUND", "任务不存在")
    events = list(
        session.scalars(
            select(CommandCenterTaskEvent)
            .where(
                CommandCenterTaskEvent.space_id == space_id,
                CommandCenterTaskEvent.task_id == task_id,
            )
            .order_by(CommandCenterTaskEvent.created_at.asc())
            .limit(200)
        ).all()
    )
    data = _serialize_task(row)
    data["events"] = [
        {
            "id": str(e.id),
            "from_status": e.from_status,
            "to_status": e.to_status,
            "actor_id": e.actor_id,
            "reason": e.reason,
            "payload": dict(e.payload_json or {}),
            "created_at": e.created_at.isoformat() if e.created_at else None,
        }
        for e in events
    ]
    return data


def list_agents(
    session: Session, space_id: UUID, *, op_slug: str | None = None
) -> list[dict[str, Any]]:
    stmt = select(CommandCenterAgentPresence).where(
        CommandCenterAgentPresence.space_id == space_id
    )
    if op_slug:
        stmt = stmt.where(CommandCenterAgentPresence.op_slug == _clean(op_slug, 80))
    rows = list(
        session.scalars(
            stmt.order_by(CommandCenterAgentPresence.updated_at.desc())
        ).all()
    )
    return [_serialize_presence(r) for r in rows]


def list_events(
    session: Session,
    space_id: UUID,
    *,
    op_slug: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Return a bounded activity feed for the command-center view.

    Existing platform activity remains the primary feed.  Command-center task
    transitions and supervisor reports are folded in as durable events too, so
    the status panel stays useful even when no separate event publisher is
    running.
    """
    from app.platform.events import serialize_activity
    from app.platform.models import ActivityEvent

    bounded_limit = max(1, min(limit, 150))
    stmt = select(ActivityEvent).where(ActivityEvent.space_id == space_id)
    if op_slug:
        stmt = stmt.where(ActivityEvent.op_slug == _clean(op_slug, 80))
    rows = session.scalars(
        stmt.order_by(ActivityEvent.created_at.desc(), ActivityEvent.id.desc()).limit(
            bounded_limit
        )
    ).all()
    events = [serialize_activity(row) for row in rows]

    task_stmt = (
        select(CommandCenterTaskEvent, CommandCenterTask)
        .join(CommandCenterTask, CommandCenterTask.id == CommandCenterTaskEvent.task_id)
        .where(
            CommandCenterTaskEvent.space_id == space_id,
            CommandCenterTask.space_id == space_id,
        )
    )
    if op_slug:
        task_stmt = task_stmt.where(CommandCenterTask.op_slug == _clean(op_slug, 80))
    for event, task in session.execute(
        task_stmt.order_by(
            CommandCenterTaskEvent.created_at.desc(), CommandCenterTaskEvent.id.desc()
        ).limit(bounded_limit)
    ).all():
        events.append(
            {
                "id": str(event.id),
                "space_id": str(space_id),
                "op_slug": task.op_slug,
                "actor_name": event.actor_id or "command-center",
                "kind": "command_center.task",
                "severity": (
                    "success"
                    if event.to_status == "verified"
                    else "error"
                    if event.to_status in {"failed", "blocked", "cancelled"}
                    else "info"
                ),
                "summary": event.reason or f"任务状态变更为 {event.to_status}",
                "payload": {
                    "task_id": str(task.id),
                    "from_status": event.from_status,
                    "to_status": event.to_status,
                    **dict(event.payload_json or {}),
                },
                "created_at": event.created_at.isoformat()
                if event.created_at
                else None,
            }
        )

    report_stmt = select(CommandCenterReport).where(
        CommandCenterReport.space_id == space_id
    )
    if op_slug:
        report_stmt = report_stmt.where(
            CommandCenterReport.op_slug == _clean(op_slug, 80)
        )
    for report in session.scalars(
        report_stmt.order_by(
            CommandCenterReport.created_at.desc(), CommandCenterReport.id.desc()
        ).limit(bounded_limit)
    ).all():
        events.append(
            {
                "id": str(report.id),
                "space_id": str(space_id),
                "op_slug": report.op_slug,
                "actor_name": report.source_agent_id or report.source_role,
                "kind": "command_center.report",
                "severity": "warn" if report.priority >= 120 else "info",
                "summary": report.summary,
                "payload": {
                    "report_kind": report.report_kind,
                    "confidence": report.confidence,
                    "priority": report.priority,
                    "facts": list(report.facts_json or []),
                    "evidence_refs": list(report.evidence_refs_json or []),
                },
                "created_at": report.created_at.isoformat()
                if report.created_at
                else None,
            }
        )

    events.sort(key=lambda item: item.get("created_at") or "", reverse=True)
    return events[:bounded_limit]


def get_global_snapshot(session: Session, space_id: UUID) -> dict[str, Any]:
    states = list(
        session.scalars(
            select(OpState)
            .where(OpState.space_id == space_id)
            .order_by(OpState.estimated_roi.desc(), OpState.op_slug.asc())
        ).all()
    )
    active_tasks = list_tasks(session, space_id, limit=200)
    agents = list_agents(session, space_id)
    latest_reports = list(
        session.scalars(
            select(CommandCenterReport)
            .where(CommandCenterReport.space_id == space_id)
            .order_by(CommandCenterReport.created_at.desc())
            .limit(20)
        ).all()
    )
    commander = next((a for a in agents if a["role"] == "commander"), None)
    release_seq, invalidation_epoch, release_available = _release_metadata(
        session, space_id
    )
    payload = {
        "status": "observing",
        "current_decision": latest_reports[0].summary
        if latest_reports
        else "当前没有新的战略决策",
        "decision": latest_reports[0].summary
        if latest_reports
        else "当前没有新的战略决策",
        "commander": commander
        or {"status": "idle", "role": "commander", "agent_id": "commander"},
        "ops": [
            {
                "op_slug": st.op_slug,
                "archetype": st.archetype,
                "main_best_score": st.main_best_score,
                "estimated_roi": st.estimated_roi,
                "online_rank": st.online_rank,
                "bench_mode": st.bench_mode,
                "no_gain_streak": st.no_gain_streak,
                "counterexample_streak": st.counterexample_streak,
                "active_task_count": sum(
                    1
                    for t in active_tasks
                    if t["op_slug"] == st.op_slug
                    and t["status"] in ACTIVE_TASK_STATUSES
                ),
                "agent_count": sum(1 for a in agents if a["op_slug"] == st.op_slug),
            }
            for st in states
        ],
        "active_tasks": [
            t for t in active_tasks if t["status"] in ACTIVE_TASK_STATUSES
        ],
        "agents": agents,
        "recent_reports": [_serialize_report(r) for r in latest_reports],
        "events": list_events(session, space_id, limit=12),
        "release_seq": release_seq,
        "invalidation_epoch": invalidation_epoch,
        "context_complete": bool(states) and release_available,
        "missing_sections": []
        if states and release_available
        else (["ops"] if not states else [])
        + (["release"] if not release_available else []),
        "generated_at": _now().isoformat(),
    }
    payload["context_version"] = hashlib.sha256(
        json.dumps(
            {k: v for k, v in payload.items() if k != "context_version"},
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        ).encode()
    ).hexdigest()
    return payload


def get_op_snapshot(session: Session, space_id: UUID, op_slug: str) -> dict[str, Any]:
    clean_op = _clean(op_slug, 80)
    state = session.scalar(
        select(OpState).where(OpState.space_id == space_id, OpState.op_slug == clean_op)
    )
    cfg = session.scalar(
        select(OpConfig).where(
            OpConfig.space_id == space_id, OpConfig.op_slug == clean_op
        )
    )
    reports = list(
        session.scalars(
            select(CommandCenterReport)
            .where(
                CommandCenterReport.space_id == space_id,
                CommandCenterReport.op_slug == clean_op,
            )
            .order_by(CommandCenterReport.created_at.desc())
            .limit(30)
        ).all()
    )
    leases = list(
        session.execute(
            select(BucketLease, OpBucket.bucket_key)
            .join(OpBucket, OpBucket.id == BucketLease.bucket_id)
            .where(BucketLease.space_id == space_id, BucketLease.op_slug == clean_op)
        ).all()
    )
    release_seq, invalidation_epoch, release_available = _release_metadata(
        session, space_id
    )
    payload = {
        "op_slug": clean_op,
        "display_name": cfg.display_name if cfg else clean_op,
        "state": {
            "archetype": state.archetype if state else None,
            "main_best_score": state.main_best_score if state else None,
            "estimated_roi": state.estimated_roi if state else None,
            "online_rank": state.online_rank if state else None,
            "bench_mode": state.bench_mode if state else None,
            "no_gain_streak": state.no_gain_streak if state else None,
            "counterexample_streak": state.counterexample_streak if state else None,
            "dossier": dict(state.dossier_json or {}) if state else {},
        },
        "tasks": list_tasks(session, space_id, op_slug=clean_op, limit=100),
        "agents": list_agents(session, space_id, op_slug=clean_op),
        "reports": [_serialize_report(r) for r in reports],
        "leases": [
            {
                "bucket_id": str(lease.bucket_id),
                "bucket_key": bucket_key,
                "holder": lease.holder_name or lease.holder_agent_id,
                "progress_note": lease.progress_note,
                "expires_at": lease.expires_at.isoformat()
                if lease.expires_at
                else None,
            }
            for lease, bucket_key in leases
        ],
        "generated_at": _now().isoformat(),
    }
    missing_sections: list[str] = []
    if state is None and cfg is None:
        missing_sections.append("op")
    if not state or not state.best_snapshot_id or state.base_rev <= 0:
        missing_sections.append("baseline")
    if not reports:
        missing_sections.append("evidence")
    if not release_available:
        missing_sections.append("release")
    payload.update(
        {
            "release_seq": release_seq,
            "invalidation_epoch": invalidation_epoch,
            "context_complete": not missing_sections,
            "missing_sections": sorted(set(missing_sections)),
        }
    )
    payload["context_version"] = hashlib.sha256(
        json.dumps(
            {k: v for k, v in payload.items() if k != "context_version"},
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        ).encode()
    ).hexdigest()
    return payload


def build_context(
    session: Session,
    space_id: UUID,
    *,
    focus_scope: str = "global",
    focus_op_slug: str | None = None,
    max_reports: int = 8,
    max_tasks: int = 12,
) -> dict[str, Any]:
    """Build model-safe context with explicit scope metadata."""
    scope = _clean(focus_scope, 20).lower()
    if scope not in {"global", "op"}:
        raise ApiError(422, "INVALID_FOCUS_SCOPE", "focus_scope 必须是 global 或 op")
    if scope == "op" and not _clean(focus_op_slug, 80):
        raise ApiError(422, "INVALID_FOCUS_SCOPE", "单题上下文必须指定 focus_op_slug")
    if scope == "op":
        snap = get_op_snapshot(session, space_id, _clean(focus_op_slug, 80))
        snap["reports"] = list(snap.get("reports") or [])[: max(1, max_reports)]
        snap["tasks"] = list(snap.get("tasks") or [])[: max(1, max_tasks)]
        return {
            "focus_scope": "op",
            "focus_op_slug": _clean(focus_op_slug, 80),
            "scope_policy": "STRICT_OP",
            "allow_cross_op_tasks": False,
            **snap,
            "snapshot": snap,
        }
    snap = get_global_snapshot(session, space_id)
    snap["recent_reports"] = list(snap.get("recent_reports") or [])[
        : max(1, max_reports)
    ]
    snap["active_tasks"] = list(snap.get("active_tasks") or [])[: max(1, max_tasks)]
    return {
        "focus_scope": "global",
        "focus_op_slug": None,
        "scope_policy": "GLOBAL",
        "allow_cross_op_tasks": True,
        **snap,
        "snapshot": snap,
    }


def create_thread(
    session: Session,
    space_id: UUID,
    *,
    mode: str = "global",
    focus_op_slug: str | None = None,
    title: str = "总指挥对话",
    created_by: str = "",
    actor_id: str | None = None,
    scope_policy: str = "GLOBAL",
) -> dict[str, Any]:
    if mode not in {"global", "focused_op", "command_review"}:
        raise ApiError(422, "INVALID_THREAD_MODE", "不支持的对话模式")
    if mode == "focused_op" and not _clean(focus_op_slug, 80):
        raise ApiError(422, "INVALID_THREAD_SCOPE", "单题对话必须指定 focus_op_slug")
    if focus_op_slug and scope_policy.upper() not in {"STRICT_OP", "OP"}:
        raise ApiError(
            422, "INVALID_THREAD_SCOPE", "指定题目会话必须使用 STRICT_OP 作用域"
        )
    row = CommandCenterThread(
        space_id=space_id,
        mode=mode,
        focus_op_slug=_clean(focus_op_slug, 80) or None,
        title=_clean(title, 160) or "总指挥对话",
        summary_json={"scope_policy": scope_policy.upper()},
        created_by=_clean(created_by or actor_id, 120),
    )
    session.add(row)
    session.flush()
    return _serialize_thread(row)


def list_threads(
    session: Session, space_id: UUID, *, limit: int = 50
) -> list[dict[str, Any]]:
    rows = list(
        session.scalars(
            select(CommandCenterThread)
            .where(CommandCenterThread.space_id == space_id)
            .order_by(CommandCenterThread.updated_at.desc())
            .limit(max(1, min(limit, 100)))
        ).all()
    )
    return [_serialize_thread(r) for r in rows]


def get_thread(session: Session, space_id: UUID, thread_id: UUID) -> dict[str, Any]:
    """Read one dialogue thread and its bounded recent messages."""
    thread = session.scalar(
        select(CommandCenterThread).where(
            CommandCenterThread.space_id == space_id,
            CommandCenterThread.id == thread_id,
        )
    )
    if thread is None:
        raise ApiError(404, "THREAD_NOT_FOUND", "对话线程不存在")
    messages = list(
        session.scalars(
            select(CommandCenterMessage)
            .where(
                CommandCenterMessage.space_id == space_id,
                CommandCenterMessage.thread_id == thread_id,
            )
            .order_by(CommandCenterMessage.created_at.asc())
            .limit(200)
        ).all()
    )
    data = _serialize_thread(thread)
    data["messages"] = [
        {
            "id": str(message.id),
            "role": message.role,
            "content": message.content,
            "intent": message.intent,
            "focus_op_slug": message.focus_op_slug,
            "context_hash": message.context_hash,
            "response": dict(message.response_json or {}),
            "processing_status": message.processing_status,
            "attempt_count": message.attempt_count,
            "available_at": message.available_at.isoformat()
            if message.available_at
            else None,
            "claimed_at": message.claimed_at.isoformat()
            if message.claimed_at
            else None,
            "completed_at": message.completed_at.isoformat()
            if message.completed_at
            else None,
            "error_message": message.error_message,
            "created_at": message.created_at.isoformat()
            if message.created_at
            else None,
        }
        for message in messages
    ]
    return data


def append_message(
    session: Session,
    space_id: UUID,
    thread_id: UUID,
    *,
    role: str = "user",
    content: str,
    intent: str = "ask_status",
    focus_op_slug: str | None = None,
    response: dict[str, Any] | None = None,
    request_command: bool = False,
    actor_id: str | None = None,
    processing_status: str | None = None,
) -> dict[str, Any]:
    thread = session.scalar(
        select(CommandCenterThread)
        .where(
            CommandCenterThread.space_id == space_id,
            CommandCenterThread.id == thread_id,
        )
        .with_for_update()
    )
    if thread is None:
        raise ApiError(404, "THREAD_NOT_FOUND", "对话线程不存在")
    requested_op = _clean(focus_op_slug, 80) or None
    if thread.focus_op_slug and requested_op and requested_op != thread.focus_op_slug:
        raise ApiError(
            409,
            "COMMAND_SCOPE_VIOLATION",
            f"当前对话已锁定 {thread.focus_op_slug}，不能切换到 {requested_op}",
        )
    effective_op = thread.focus_op_slug or requested_op
    if thread.mode == "focused_op" and effective_op != thread.focus_op_slug:
        raise ApiError(409, "COMMAND_SCOPE_VIOLATION", "对话线程已锁定单题范围")
    if request_command and thread.mode == "focused_op" and not effective_op:
        raise ApiError(409, "COMMAND_SCOPE_VIOLATION", "下发指令时必须保留单题作用域")
    context_hash = hashlib.sha256(
        json.dumps({"mode": thread.mode, "op": effective_op}, sort_keys=True).encode()
    ).hexdigest()
    response_payload = dict(response or {})
    if request_command:
        response_payload.setdefault("request_command", True)
    if actor_id:
        response_payload.setdefault("actor_id", _clean(actor_id, 120))
    effective_processing_status = processing_status or (
        "queued" if _clean(role, 24) == "user" else "completed"
    )
    if effective_processing_status not in {
        "queued",
        "running",
        "completed",
        "failed",
        "cancelled",
    }:
        raise ApiError(422, "INVALID_MESSAGE_STATUS", "不支持的消息处理状态")
    row = CommandCenterMessage(
        space_id=space_id,
        thread_id=thread_id,
        role=_clean(role, 24),
        content=_clean(content, 12000),
        intent=_clean(intent, 40),
        focus_op_slug=effective_op,
        context_hash=context_hash,
        response_json=response_payload,
        processing_status=effective_processing_status,
        completed_at=_now() if effective_processing_status == "completed" else None,
    )
    session.add(row)
    thread.updated_at = _now()
    session.flush()
    return {
        "id": str(row.id),
        "thread_id": str(thread_id),
        "role": row.role,
        "content": row.content,
        "intent": row.intent,
        "focus_op_slug": row.focus_op_slug,
        "context_hash": row.context_hash,
        "response": dict(row.response_json or {}),
        "processing_status": row.processing_status,
        "attempt_count": row.attempt_count,
        "available_at": row.available_at.isoformat() if row.available_at else None,
        "claimed_at": row.claimed_at.isoformat() if row.claimed_at else None,
        "completed_at": row.completed_at.isoformat() if row.completed_at else None,
        "error_message": row.error_message,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


__all__ = [
    "append_message",
    "ack_task",
    "build_context",
    "create_task",
    "create_thread",
    "get_global_snapshot",
    "get_op_snapshot",
    "get_thread",
    "get_task",
    "ingest_report",
    "list_agents",
    "list_events",
    "list_tasks",
    "list_threads",
    "report_task_result",
    "review_task",
    "verify_task",
]
