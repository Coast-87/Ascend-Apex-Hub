"""Command Center core.

This module is the narrow seam between the global commander, per-op supervisors,
probe executors and the user-facing dialogue. It owns scoped reports, executable
task lifecycles, agent presence and context assembly. Slow model calls remain
outside this module.
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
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
    CommanderDirective,
    EvalJob,
    ExperimentRun,
    JudgeSubmission,
    JudgeSubmitter,
    NpuNode,
    OpBucket,
    OpConfig,
    OpState,
    ProbeFact,
    ProbeRecord,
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
BOARD_TASK_STATUSES = ACTIVE_TASK_STATUSES | {"blocked"}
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
AGENT_STALE_AFTER = timedelta(minutes=15)
ACTIVE_AGENT_STATUSES = frozenset(
    {
        "running",
        "summarizing",
        "analyzing",
        "planning",
        "waiting_probe",
        "waiting_eval",
        "waiting_evidence",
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


def _serialize_presence(
    row: CommandCenterAgentPresence, *, now: datetime | None = None
) -> dict[str, Any]:
    current = now or _now()
    heartbeat = row.last_heartbeat_at
    if heartbeat is not None and heartbeat.tzinfo is None:
        heartbeat = heartbeat.replace(tzinfo=UTC)
    is_stale = row.status not in {"offline", "stale"} and (
        heartbeat is None or (current - heartbeat.astimezone(UTC)) >= AGENT_STALE_AFTER
    )
    effective_status = "stale" if is_stale else row.status
    is_working = (
        not is_stale
        and row.status not in {"idle", "offline", "stale"}
        and (row.current_task_id is not None or row.status in ACTIVE_AGENT_STATUSES)
    )
    return {
        "id": str(row.id),
        "agent_id": row.agent_id,
        "role": row.role,
        "op_slug": row.op_slug,
        "status": effective_status,
        "reported_status": row.status,
        "is_stale": is_stale,
        "is_working": is_working,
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
    # Task transitions are part of the live Command Center feed.  Keep the
    # durable task-event row as the source of detail and publish a compact
    # activity envelope for SSE subscribers.
    from app.platform.events import emit_activity

    emit_activity(
        session,
        space_id=task.space_id,
        op_slug=task.op_slug,
        actor_name=actor_id or "command-center",
        kind="command_center.task",
        severity=(
            "success"
            if task.status == "verified"
            else "error"
            if task.status in {"failed", "blocked", "cancelled"}
            else "info"
        ),
        summary=reason or f"任务状态变更为 {task.status}",
        payload={
            "task_id": str(task.id),
            "from_status": previous,
            "to_status": task.status,
            **dict(payload or {}),
        },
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
    emit_event: bool = True,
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
    if emit_event:
        from app.platform.events import emit_activity

        emit_activity(
            session,
            space_id=space_id,
            op_slug=op_slug,
            actor_name=source_agent_id or source_role or "command-center",
            kind="command_center.report",
            severity="warn"
            if report_kind in {"blocked", "evidence_conflict", "stagnation"}
            else "info",
            summary=_clean(summary, 500),
            payload={
                "report_id": str(row.id),
                "source_role": _clean(source_role, 32),
                "report_kind": _clean(report_kind, 40),
                "confidence": confidence,
                "priority": max(0, min(int(priority), 200)),
            },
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
    if (approval_status == "pending" and status != "proposed") or (
        approval_status == "rejected" and status != "cancelled"
    ):
        raise ApiError(
            422,
            "INVALID_TASK_APPROVAL_STATE",
            "待审批任务须为 proposed，驳回任务须为 cancelled",
        )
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


def _load_task(
    session: Session, space_id: UUID, task_id: UUID, *, lock: bool = True
) -> CommandCenterTask:
    stmt = select(CommandCenterTask).where(
        CommandCenterTask.space_id == space_id, CommandCenterTask.id == task_id
    )
    if lock:
        stmt = stmt.with_for_update()
    row = session.scalar(stmt.execution_options(populate_existing=True))
    if row is None:
        raise ApiError(404, "TASK_NOT_FOUND", "任务不存在")
    if lock and (row.result_json or {}).get("handoff") == "protocol_v2":
        raise ApiError(409, "PROTOCOL_V2_REQUIRED", "此计划须通过版本化协议处理")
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
    if task.status not in {"queued", "acknowledged"} or task.approval_status not in {
        "approved",
        "not_required",
    }:
        raise ApiError(409, "TASK_NOT_ACKNOWLEDGEABLE", "仅可领取已经审批的队列任务")
    if task.expires_at and task.expires_at <= _now():
        raise ApiError(409, "TASK_EXPIRED", "任务已过期，无法领取")
    task.target_agent_id = _clean(agent_id, 120)
    if task.status == "queued":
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
    if task.status not in {"acknowledged", "running", "waiting_evidence"}:
        raise ApiError(409, "TASK_NOT_REPORTABLE", "任务须已领取且尚未核销才能回报")
    if agent_id and not task.target_agent_id:
        task.target_agent_id = _clean(agent_id, 120)
    # Preserve command-center linkage metadata (for example the mirrored
    # legacy directive id) when an adapter reports a later execution result.
    # Adapters are allowed to add fields, but a result report must not erase
    # the durable cross-ledger association created at task generation time.
    previous_result = dict(task.result_json or {})
    incoming_result = dict(result or {})
    incoming_result.pop("legacy_directive_id", None)
    task.result_json = {**previous_result, **incoming_result}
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


def _probe_has_evidence(session: Session, probe: ProbeRecord) -> bool:
    if probe.status != "completed":
        return False
    if any(
        value is not None and math.isfinite(value)
        for value in (probe.score, probe.est_hid)
    ):
        return True
    timings = probe.vis_times_json
    if isinstance(timings, dict):
        values = list(timings.values())
    else:
        values = timings if isinstance(timings, list) else []
    if any(
        (type(value) is int and value > 0)
        or (type(value) is float and math.isfinite(value) and value > 0)
        for value in values
    ):
        return True
    return (
        session.scalar(
            select(ProbeFact.id)
            .where(
                ProbeFact.space_id == probe.space_id,
                ProbeFact.op_slug == probe.op_slug,
                ProbeFact.probe_record_id == probe.id,
                ProbeFact.status.in_(("verified", "pinned")),
            )
            .limit(1)
        )
        is not None
    )


def _valid_verification_evidence(
    session: Session,
    task: CommandCenterTask,
    evidence_refs: list[str],
) -> list[str]:
    if not evidence_refs:
        raise ApiError(422, "TASK_EVIDENCE_REQUIRED", "通过验收需要可核验的题内证据")
    try:
        evidence_ids = list(dict.fromkeys(UUID(str(ref)) for ref in evidence_refs))
    except (TypeError, ValueError) as error:
        raise ApiError(422, "INVALID_TASK_EVIDENCE", "证据引用必须是有效 ID") from error

    result = task.result_json or {}
    probe_id = str(result.get("probe_id") or "")
    run_id = str(result.get("run_id") or "")
    reported = result.get("evidence_refs")
    linked = {probe_id, run_id, str(result.get("distillation_report_id") or "")}
    if isinstance(reported, list):
        linked.update(str(ref) for ref in reported)

    # Resolve only persisted work and evidence from this space and problem.
    # A task anchored to a probe or run must include that work record too.
    refs = {str(ref) for ref in evidence_ids}
    for anchor in (probe_id, run_id):
        if anchor and anchor not in refs:
            raise ApiError(
                422, "TASK_EVIDENCE_REQUIRED", "验收必须包含已关联的探针或实验"
            )

    def scoped_rows(model):
        return session.scalars(
            select(model).where(
                model.id.in_(evidence_ids),
                model.space_id == task.space_id,
                model.op_slug == task.op_slug,
            )
        ).all()

    accepted = {
        probe.id
        for probe in scoped_rows(ProbeRecord)
        if _probe_has_evidence(session, probe)
    }
    accepted.update(
        fact.id
        for fact in scoped_rows(ProbeFact)
        if fact.status in {"verified", "pinned"}
        and (not probe_id or str(fact.probe_record_id) == probe_id)
    )
    accepted.update(
        report.id
        for report in scoped_rows(CommandCenterReport)
        if (report.facts_json or report.evidence_refs_json)
        and (not probe_id or probe_id in (report.evidence_refs_json or []))
    )
    for run in scoped_rows(ExperimentRun):
        has_result = session.scalar(
            select(EvalJob.id)
            .where(
                EvalJob.space_id == task.space_id,
                EvalJob.run_id == run.id,
                EvalJob.status == "passed",
                EvalJob.finished_at.is_not(None),
            )
            .limit(1)
        ) or session.scalar(
            select(JudgeSubmission.id)
            .where(
                JudgeSubmission.space_id == task.space_id,
                JudgeSubmission.op_slug == task.op_slug,
                JudgeSubmission.run_id == run.id,
                JudgeSubmission.queue_status == "completed",
                JudgeSubmission.score.is_not(None),
            )
            .limit(1)
        )
        if has_result:
            accepted.add(run.id)
    if any(ref not in accepted or str(ref) not in linked for ref in evidence_ids):
        raise ApiError(
            422,
            "INVALID_TASK_EVIDENCE",
            "证据须属于当前空间和题目，且已关联到本任务结果",
        )
    return [str(ref) for ref in evidence_ids]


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
    from app.platform.probe_protocol import legacy_mode

    if (
        passed
        and legacy_mode(task.task_kind) == "device_measurement"
        and (
            task.expires_at
            and task.expires_at <= _now()
            or not (task.result_json or {}).get("probe_id")
        )
    ):
        raise ApiError(409, "PROBE_REVIEW_REQUIRED", "探针已过期或缺少绑定的观测")
    if task.status not in {"running", "waiting_evidence"}:
        raise ApiError(
            409, "TASK_NOT_VERIFIABLE", f"任务当前状态 {task.status} 不能验收"
        )
    data = dict(verification or {})
    refs = evidence_refs if evidence_refs is not None else data.get("evidence_refs")
    if passed:
        if refs is not None and not isinstance(refs, list):
            raise ApiError(422, "INVALID_TASK_EVIDENCE", "证据引用必须是 ID 列表")
        data["evidence_refs"] = _valid_verification_evidence(
            session, task, list(refs or [])[:30]
        )
    else:
        data.pop("evidence_refs", None)
    if summary:
        data["summary"] = _clean(summary, 2000)
    if actor_name:
        actor_id = actor_name
    data.update(
        {
            "passed": bool(passed),
            "verified_by": _clean(actor_id, 120),
            "verified_at": _now().isoformat(),
        }
    )
    task.verification_json = data
    if legacy_mode(task.task_kind) == "device_measurement":
        task.result_json = {
            **(task.result_json or {}),
            "acceptance": "accepted" if passed else "returned",
        }
    target = "verified" if passed else "failed"
    _transition_task(
        session,
        task,
        target,
        actor_id=actor_id,
        reason=reason or ("验收通过" if passed else "验收失败"),
        payload=data,
    )
    session.flush()
    return _serialize_task(task)


def _apply_task_review(
    session: Session,
    task: CommandCenterTask,
    *,
    approved: bool,
    actor_id: str,
    reason: str,
) -> None:
    if task.status != "proposed" or task.approval_status not in {
        "pending",
        "not_required",
    }:
        raise ApiError(
            409,
            "TASK_NOT_REVIEWABLE",
            f"任务当前状态 {task.status}/{task.approval_status} 不能审批",
        )
    if approved and task.expires_at and task.expires_at <= _now():
        raise ApiError(409, "TASK_EXPIRED", "任务已过期，无法批准")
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


def _sync_mirrored_directive_review(
    session: Session,
    directive: CommanderDirective,
    *,
    action: str,
    actor_id: str,
    requested_task_id: UUID | None = None,
    reason: str = "",
) -> None:
    """Synchronize linked tasks while the caller holds the directive row lock."""
    if directive.source != "ai_commander" or not (directive.criteria_json or {}).get(
        "command_center_message_id"
    ):
        if requested_task_id is not None:
            raise ApiError(
                409, "INVALID_LEGACY_DIRECTIVE_LINK", "该指令不是总指挥任务镜像"
            )
        return
    if action not in {"approve", "reject", "revoke"}:
        return
    linked = session.scalars(
        select(CommandCenterTask)
        .where(
            CommandCenterTask.space_id == directive.space_id,
            CommandCenterTask.result_json["legacy_directive_id"].astext
            == str(directive.id),
        )
        .order_by(CommandCenterTask.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()
    missing_requested = requested_task_id is not None and not any(
        task.id == requested_task_id for task in linked
    )
    if missing_requested or any(task.op_slug != directive.op_slug for task in linked):
        raise ApiError(
            409, "INVALID_LEGACY_DIRECTIVE_LINK", "旧指令与任务的镜像 ID 或题目不匹配"
        )
    for task in linked:
        if task.status == "proposed" and action in {"approve", "reject"}:
            _apply_task_review(
                session,
                task,
                approved=action == "approve",
                actor_id=actor_id,
                reason=reason,
            )
        elif action == "revoke" and task.status in ACTIVE_TASK_STATUSES | {"blocked"}:
            if task.approval_status == "pending":
                task.approval_status = "rejected"
            _transition_task(
                session, task, "cancelled", actor_id=actor_id, reason="关联旧指令已撤销"
            )
        elif task.id == requested_task_id and not (
            (action == "approve" and task.approval_status == "approved")
            or (action == "reject" and task.approval_status == "rejected")
        ):
            raise ApiError(409, "TASK_NOT_REVIEWABLE", "关联任务当前状态不能审批")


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
    """Approve or reject a task, with the legacy directive as the lock owner."""
    task = _load_task(session, space_id, task_id, lock=False)
    if op_slug and task.op_slug != _clean(op_slug, 80):
        raise ApiError(409, "COMMAND_SCOPE_VIOLATION", "任务不属于请求的题目")
    legacy_id = (task.result_json or {}).get("legacy_directive_id")
    if legacy_id:
        try:
            legacy_uuid = UUID(str(legacy_id))
        except (TypeError, ValueError) as error:
            raise ApiError(
                409, "INVALID_LEGACY_DIRECTIVE_LINK", "任务关联的旧指令 ID 无效"
            ) from error
        from app.platform import commander

        commander.update_directive_status(
            session,
            space_id,
            legacy_uuid,
            action="approve" if approved else "reject",
            actor_name=actor_id,
            command_center_task_id=task.id,
            command_center_review_reason=reason,
        )
        task = _load_task(session, space_id, task_id)
    else:
        task = _load_task(session, space_id, task_id)
        _apply_task_review(
            session, task, approved=approved, actor_id=actor_id, reason=reason
        )
    session.flush()
    return _serialize_task(task)


def count_board_tasks(session: Session, space_id: UUID) -> int:
    """The navigation badge always covers the whole workspace."""
    return (
        session.scalar(
            select(func.count())
            .select_from(CommandCenterTask)
            .where(
                CommandCenterTask.space_id == space_id,
                CommandCenterTask.status.in_(BOARD_TASK_STATUSES),
            )
        )
        or 0
    )


def list_tasks(
    session: Session,
    space_id: UUID,
    *,
    op_slug: str | None = None,
    status: str | None = None,
    board_only: bool = False,
    limit: int = 50,
) -> list[dict[str, Any]]:
    stmt = select(CommandCenterTask).where(CommandCenterTask.space_id == space_id)
    if op_slug:
        stmt = stmt.where(CommandCenterTask.op_slug == _clean(op_slug, 80))
    if status:
        stmt = stmt.where(CommandCenterTask.status == status)
    # Filter before limiting so that completed work cannot hide pending approvals.
    if board_only:
        stmt = stmt.where(CommandCenterTask.status.in_(BOARD_TASK_STATUSES))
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
    now = _now()
    return [_serialize_presence(r, now=now) for r in rows]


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
    stmt = select(ActivityEvent).where(
        ActivityEvent.space_id == space_id,
        ActivityEvent.kind.notin_(("command_center.task", "command_center.report")),
    )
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
        severity = (
            "warn"
            if report.report_kind in {"blocked", "evidence_conflict", "stagnation"}
            else "info"
        )
        events.append(
            {
                "id": str(report.id),
                "space_id": str(space_id),
                "op_slug": report.op_slug,
                "actor_name": report.source_agent_id or report.source_role,
                "kind": "command_center.report",
                "severity": severity,
                "summary": report.summary,
                "payload": {
                    "report_id": str(report.id),
                    "source_role": report.source_role,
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
    commander = next(
        (a for a in agents if a["role"] == "commander"),
        {"status": "idle", "role": "commander", "agent_id": "commander"},
    )
    commander_report = session.scalar(
        select(CommandCenterReport)
        .where(
            CommandCenterReport.space_id == space_id,
            CommandCenterReport.source_role == "commander",
        )
        .order_by(CommandCenterReport.created_at.desc(), CommandCenterReport.id.desc())
        .limit(1)
    )
    commander_reply = session.scalar(
        select(CommandCenterMessage)
        .where(
            CommandCenterMessage.space_id == space_id,
            CommandCenterMessage.role == "assistant",
            CommandCenterMessage.intent == "commander_answer",
            CommandCenterMessage.processing_status == "completed",
        )
        .order_by(
            CommandCenterMessage.created_at.desc(), CommandCenterMessage.id.desc()
        )
        .limit(1)
    )
    decision = "当前没有新的战略决策"
    decision_op = None
    if commander_reply and (
        not commander_report
        or commander_reply.created_at >= commander_report.created_at
    ):
        decision = _clean(
            (commander_reply.response_json or {}).get("decision")
            or commander_reply.content,
            1200,
        )
        decision_op = commander_reply.focus_op_slug
    elif commander_report:
        decision = commander_report.summary
        decision_op = commander_report.op_slug
    release_seq, invalidation_epoch, release_available = _release_metadata(
        session, space_id
    )
    team_infra: dict[str, int] = {
        "npu_total": 0,
        "npu_online": 0,
        "npu_busy": 0,
        "eval_queue_depth": 0,
        "judge_submitters_online": 0,
        "judge_queue_depth": 0,
    }
    try:
        npu_rows = session.execute(
            select(NpuNode.status, func.count())
            .where(NpuNode.space_id == space_id)
            .group_by(NpuNode.status)
        ).all()
        for status_val, cnt in npu_rows:
            st = str(status_val or "").lower()
            n = int(cnt or 0)
            team_infra["npu_total"] += n
            if st in {"online", "busy"}:
                team_infra["npu_online"] += n
            if st == "busy":
                team_infra["npu_busy"] += n
        team_infra["eval_queue_depth"] = int(
            session.scalar(
                select(func.count())
                .select_from(EvalJob)
                .where(EvalJob.space_id == space_id, EvalJob.status == "queued")
            )
            or 0
        )
        team_infra["judge_submitters_online"] = int(
            session.scalar(
                select(func.count())
                .select_from(JudgeSubmitter)
                .where(
                    JudgeSubmitter.space_id == space_id,
                    JudgeSubmitter.status == "online",
                )
            )
            or 0
        )
        team_infra["judge_queue_depth"] = int(
            session.scalar(
                select(func.count())
                .select_from(JudgeSubmission)
                .where(
                    JudgeSubmission.space_id == space_id,
                    JudgeSubmission.queue_status == "queued",
                )
            )
            or 0
        )
    except Exception:
        pass
    payload = {
        "status": commander["status"],
        "current_decision": decision,
        "decision": decision,
        "decision_op_slug": decision_op,
        "commander": commander,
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
                "agent_count": sum(
                    1
                    for a in agents
                    if a["op_slug"] == st.op_slug and bool(a.get("is_working"))
                ),
            }
            for st in states
        ],
        "active_tasks": [
            t for t in active_tasks if t["status"] in ACTIVE_TASK_STATUSES
        ],
        "agents": agents,
        "recent_reports": [_serialize_report(r) for r in latest_reports],
        "events": list_events(session, space_id, limit=12),
        "team_infra": team_infra,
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
    from app.platform.models import ExperimentRun, ProbeRecord

    recent_runs_rows = list(
        session.scalars(
            select(ExperimentRun)
            .where(
                ExperimentRun.space_id == space_id,
                ExperimentRun.op_slug == clean_op,
            )
            .order_by(ExperimentRun.created_at.desc())
            .limit(5)
        ).all()
    )
    recent_probes_rows = list(
        session.scalars(
            select(ProbeRecord)
            .where(
                ProbeRecord.space_id == space_id,
                ProbeRecord.op_slug == clean_op,
                ProbeRecord.status == "completed",
                ProbeRecord.is_noise_only.is_(False),
            )
            .order_by(ProbeRecord.created_at.desc())
            .limit(5)
        ).all()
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
        "recent_runs": [
            {
                "id": str(r.id),
                "base_rev": r.base_rev,
                "strategy_tag": r.strategy_tag,
                "local_proxy": r.local_proxy,
                "probe_median_score": r.probe_median_score,
                "hv": r.hv,
                "guard_passed": r.guard_passed,
                "accuracy_passed": r.accuracy_passed,
                "decision": r.decision,
                "fail_reason": (r.fail_reason or "")[:140],
            }
            for r in recent_runs_rows
        ],
        "recent_probes": [
            {
                "id": str(p.id),
                "sig": p.target_signature,
                "score": p.score,
                "est_hid": p.est_hid,
                "conclusion": (p.conclusion or "")[:160],
            }
            for p in recent_probes_rows
        ],
        "tasks": list_tasks(session, space_id, op_slug=clean_op, limit=100),
        "agents": list_agents(session, space_id, op_slug=clean_op),
        "reports": [_serialize_report(r) for r in reports],
        "events": list_events(session, space_id, op_slug=clean_op, limit=50),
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
            .order_by(
                CommandCenterMessage.created_at.desc(), CommandCenterMessage.id.desc()
            )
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
        for message in reversed(messages)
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
    from app.platform.events import emit_activity

    emit_activity(
        session,
        space_id=space_id,
        op_slug=effective_op,
        actor_name=actor_id or row.role or "command-center",
        kind="command_center.message_queued"
        if row.processing_status == "queued"
        else "command_center.message_completed",
        severity="info",
        summary=(
            "总指挥消息已入队"
            if row.processing_status == "queued"
            else "总指挥消息已写入"
        ),
        payload={
            "message_id": str(row.id),
            "thread_id": str(thread_id),
            "processing_status": row.processing_status,
        },
    )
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
