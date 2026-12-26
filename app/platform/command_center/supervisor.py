"""Deterministic per-op supervisor runner.

The supervisor is intentionally a small, durable adapter at the Command Center
seam.  It reads one op snapshot, emits a bounded report, and optionally creates
one strictly scoped follow-up task.  LLM-backed deep reasoning remains owned by
the commander ticket and dialogue executor.  This runner keeps progress monitoring
and wake-up decisions reliable when a model provider is unavailable.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import and_, exists, func, or_, select, text
from sqlalchemy.orm import Session

from app.platform import command_center as cc
from app.platform.models import (
    BucketLease,
    CommandCenterReport,
    CommandCenterTask,
    EvalJob,
    ExperimentRun,
    JudgeSubmission,
    OpState,
    ProbeRecord,
)

logger = logging.getLogger(__name__)

SUPERVISOR_ROLE = "supervisor"
SUPERVISOR_COOLDOWN = timedelta(minutes=5)
ACTIVE_PROBE_WINDOW = timedelta(minutes=60)
ACTIVE_EVAL_STATUSES = ("queued", "running")
ACTIVE_SUBMISSION_STATUSES = ("queued", "dispatched")
CLAIMED_TASK_STATUSES = ("acknowledged", "running", "waiting_evidence")
SUPERVISOR_PREFIX = "supervisor-"
PROBE_AGENT_PREFIX = "probe-agent-"


def _now() -> datetime:
    return datetime.now(UTC)


def _clean(value: Any, limit: int = 1000) -> str:
    return str(value or "").strip()[:limit]


def supervisor_agent_id(op_slug: str) -> str:
    return f"{SUPERVISOR_PREFIX}{_clean(op_slug, 80)}"


def probe_agent_id(op_slug: str) -> str:
    return f"{PROBE_AGENT_PREFIX}{_clean(op_slug, 80)}"


def active_op_exists_clause(
    now: datetime,
    *,
    space_id_expr: Any = OpState.space_id,
    op_slug_expr: Any = OpState.op_slug,
    probe_window: timedelta = ACTIVE_PROBE_WINDOW,
) -> Any:
    """Return a SQLAlchemy EXISTS clause matching ops with live work."""
    cutoff = now - probe_window
    has_active_lease = exists(
        select(1).where(
            BucketLease.space_id == space_id_expr,
            BucketLease.op_slug == op_slug_expr,
            BucketLease.expires_at > now,
        )
    )
    has_active_task = exists(
        select(1).where(
            CommandCenterTask.space_id == space_id_expr,
            CommandCenterTask.op_slug == op_slug_expr,
            CommandCenterTask.status.in_(tuple(cc.ACTIVE_TASK_STATUSES)),
            or_(
                ~CommandCenterTask.created_by.like(f"{SUPERVISOR_PREFIX}%"),
                CommandCenterTask.status.in_(CLAIMED_TASK_STATUSES),
            ),
        )
    )
    has_active_eval = exists(
        select(1)
        .select_from(EvalJob)
        .join(ExperimentRun, EvalJob.run_id == ExperimentRun.id)
        .where(
            ExperimentRun.space_id == space_id_expr,
            ExperimentRun.op_slug == op_slug_expr,
            EvalJob.status.in_(ACTIVE_EVAL_STATUSES),
        )
    )
    has_active_submission = exists(
        select(1).where(
            JudgeSubmission.space_id == space_id_expr,
            JudgeSubmission.op_slug == op_slug_expr,
            JudgeSubmission.queue_status.in_(ACTIVE_SUBMISSION_STATUSES),
        )
    )
    has_active_probe = exists(
        select(1).where(
            ProbeRecord.space_id == space_id_expr,
            ProbeRecord.op_slug == op_slug_expr,
            or_(
                ProbeRecord.status == "running",
                and_(
                    ProbeRecord.status != "cancelled",
                    func.coalesce(ProbeRecord.reported_at, ProbeRecord.created_at)
                    >= cutoff,
                ),
            ),
        )
    )
    return or_(
        has_active_lease,
        has_active_task,
        has_active_eval,
        has_active_submission,
        has_active_probe,
    )


def op_has_active_work(
    session: Session,
    space_id: UUID,
    op_slug: str,
    *,
    now: datetime | None = None,
    probe_window: timedelta = ACTIVE_PROBE_WINDOW,
) -> bool:
    """Return True only when an op currently has live leases, tasks, jobs, or recent probes."""
    clean_op = _clean(op_slug, 80)
    if not clean_op:
        return False
    cur_now = now or _now()
    if cur_now.tzinfo is None:
        cur_now = cur_now.replace(tzinfo=UTC)
    return bool(
        session.scalar(
            select(
                active_op_exists_clause(
                    cur_now,
                    space_id_expr=space_id,
                    op_slug_expr=clean_op,
                    probe_window=probe_window,
                )
            )
        )
    )


def _active_tasks(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    tasks = snapshot.get("tasks") or snapshot.get("active_tasks") or []
    return [
        task
        for task in tasks
        if isinstance(task, dict)
        and str(task.get("status") or "").lower() in cc.ACTIVE_TASK_STATUSES
    ]


def build_supervisor_report(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Build a deterministic short report from one op snapshot.

    The function has no database or model dependency, which makes the wake-up
    policy easy to audit and keeps tests independent from provider setup.
    """
    op_slug = _clean(snapshot.get("op_slug"), 80)
    state = snapshot.get("state") if isinstance(snapshot.get("state"), dict) else {}
    tasks = _active_tasks(snapshot)
    no_gain = int(state.get("no_gain_streak") or 0)
    counterexamples = int(state.get("counterexample_streak") or 0)
    bench_mode = _clean(state.get("bench_mode") or "NORMAL", 32).upper()
    reports = snapshot.get("reports") or []
    last_report = reports[0] if reports and isinstance(reports[0], dict) else {}
    raw_dos = (
        state.get("dossier_json") if isinstance(state.get("dossier_json"), dict) else {}
    )
    raw_alerts = (
        raw_dos.get("infra_alerts")
        if isinstance(raw_dos.get("infra_alerts"), list)
        else []
    )
    active_infra_alerts = [
        a
        for a in raw_alerts
        if isinstance(a, dict)
        and not a.get("resolved_at")
        and a.get("status") != "resolved"
    ]

    facts = [
        {"name": "active_task_count", "value": len(tasks)},
        {"name": "no_gain_streak", "value": no_gain},
        {"name": "counterexample_streak", "value": counterexamples},
        {"name": "bench_mode", "value": bench_mode},
        {"name": "active_infra_alert_count", "value": len(active_infra_alerts)},
    ]
    priority = 50
    report_kind = "heartbeat"
    agent_status = "observing"
    blocked_reason = ""
    follow_up: dict[str, Any] | None = None

    if bench_mode == "HALT_FOR_HUMAN":
        summary = f"{op_slug} 已暂停等待人工处理，监督 Agent 不会自动改派任务"
        report_kind = "blocked"
        agent_status = "blocked"
        blocked_reason = "HALT_FOR_HUMAN"
        priority = 100
    elif counterexamples >= 2:
        summary = (
            f"{op_slug} 出现 {counterexamples} 次反例，先暂停扩展实验并请求证据复核"
        )
        report_kind = "evidence_conflict"
        agent_status = "waiting_eval"
        priority = 90
        follow_up = {
            "task_kind": "COLLECT_EVIDENCE",
            "title": "复核本题反例与线上分数一致性",
            "goal": "收集最近反例、线上分数和本地测量，确认是否存在代理与线上失配",
            "expected_signal": "得到可核验的反例证据和一致性结论",
            "abort_rule": "缺少可复现输入或正确性门禁失败时停止",
        }
    elif no_gain >= 3:
        summary = (
            f"{op_slug} 连续 {no_gain} 轮无收益，已标记深度诊断，先复核同题历史与反例"
        )
        report_kind = "stagnation"
        agent_status = "planning"
        priority = 90
        facts.append({"name": "needs_deep_diagnosis", "value": True})
        follow_up = {
            "task_kind": "COLLECT_EVIDENCE",
            "title": "复核单题停滞的证据缺口",
            "target_path": f"stagnation_diag:{op_slug}",
            "goal": "按 ascend-apex-probe 先复核本题已有证据，列出可区分的解释。停滞不授予外发权限",
            "expected_signal": "返回来源、适用范围与反例，可保留未知或零新增",
            "abort_rule": "已有充分证据、无法区分或缺授权时停止，不追加测量",
        }
    elif tasks:
        executing = [
            t for t in tasks if str(t.get("status") or "").lower() != "proposed"
        ]
        pending_approval = [
            t for t in tasks if str(t.get("status") or "").lower() == "proposed"
        ]
        if executing:
            extra = (
                f"（另有 {len(pending_approval)} 个待审批）" if pending_approval else ""
            )
            summary = f"{op_slug} 有 {len(executing)} 个任务进行中，监督 Agent 等待结果和证据{extra}"
            report_kind = "progress"
            agent_status = "waiting_eval"
        else:
            summary = (
                f"{op_slug} 有 {len(pending_approval)} 个任务待队长审批，等待确认后派发"
            )
            report_kind = "pending_approval"
            agent_status = "observing"
        priority = max(
            50, min(80, max(int(task.get("priority") or 50) for task in tasks))
        )
    else:
        summary = f"{op_slug} 当前没有活跃任务，监督 Agent 保持观察"

    if last_report.get("summary") == summary:
        facts.append({"name": "unchanged_since_last_report", "value": True})
    return {
        "op_slug": op_slug,
        "summary": summary,
        "facts": facts,
        "evidence_refs": [],
        "confidence": "high" if bench_mode == "HALT_FOR_HUMAN" else "medium",
        "priority": priority,
        "report_kind": report_kind,
        "agent_status": agent_status,
        "blocked_reason": blocked_reason,
        "follow_up": follow_up,
    }


def should_emit_report(
    latest: CommandCenterReport | None,
    report: dict[str, Any],
    *,
    now: datetime | None = None,
) -> bool:
    """Suppress unchanged heartbeat reports during a short cooldown."""
    if latest is None:
        return True
    current = now or _now()
    created = latest.created_at
    if created is None:
        return True
    if created.tzinfo is None:
        created = created.replace(tzinfo=UTC)
    if latest.summary != report["summary"]:
        return True
    return current - created.astimezone(UTC) >= SUPERVISOR_COOLDOWN


def _find_recent_follow_up(
    session: Session, space_id: UUID, op_slug: str, task_kind: str
) -> CommandCenterTask | None:
    return session.scalar(
        select(CommandCenterTask)
        .where(
            CommandCenterTask.space_id == space_id,
            CommandCenterTask.op_slug == op_slug,
            CommandCenterTask.task_kind == task_kind,
            CommandCenterTask.status.in_(tuple(cc.ACTIVE_TASK_STATUSES)),
        )
        .order_by(CommandCenterTask.created_at.desc())
        .limit(1)
    )


def run_supervisor_for_op(
    session: Session,
    space_id: UUID,
    op_slug: str,
    *,
    force: bool = False,
    create_follow_up: bool = True,
) -> dict[str, Any] | None:
    """Run one supervisor cycle for exactly one op.

    Every write carries the same ``focus_op_slug`` and ``STRICT_OP`` policy.
    The function returns ``None`` when no op exists or an unchanged heartbeat is
    inside the cooldown window.
    """
    clean_op = _clean(op_slug, 80)
    # The worker can be run by more than one process.  Serialize the complete
    # read/decide/write cycle for one space and one op so two workers cannot
    # both emit the same report or create the same follow-up task.
    bind = session.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
            {"lock_key": f"command-center-supervisor:{space_id}:{clean_op}"},
        )
    state = session.scalar(
        select(OpState).where(
            OpState.space_id == space_id,
            OpState.op_slug == clean_op,
        )
    )
    if state is None:
        return None
    if not force and not op_has_active_work(session, space_id, clean_op):
        return None
    snapshot = cc.get_op_snapshot(session, space_id, clean_op)
    report = build_supervisor_report(snapshot)
    latest = session.scalar(
        select(CommandCenterReport)
        .where(
            CommandCenterReport.space_id == space_id,
            CommandCenterReport.op_slug == clean_op,
            CommandCenterReport.source_role == SUPERVISOR_ROLE,
        )
        .order_by(CommandCenterReport.created_at.desc())
        .limit(1)
    )
    if not force and not should_emit_report(latest, report):
        return None

    supervisor_id = supervisor_agent_id(clean_op)
    follow_up = report.get("follow_up")
    existing_task = None
    if create_follow_up and isinstance(follow_up, dict):
        existing_task = _find_recent_follow_up(
            session, space_id, clean_op, _clean(follow_up.get("task_kind"), 40)
        )
    new_signal = latest is None or latest.summary != report["summary"]
    persisted = cc.ingest_report(
        session,
        space_id,
        source_role=SUPERVISOR_ROLE,
        source_agent_id=supervisor_id,
        op_slug=clean_op,
        report_kind=report["report_kind"],
        summary=report["summary"],
        facts=report["facts"],
        evidence_refs=report["evidence_refs"],
        confidence=report["confidence"],
        priority=report["priority"],
        agent_status=report["agent_status"],
        blocked_reason=report["blocked_reason"],
        metadata={"focus_op_slug": clean_op, "scope_policy": "STRICT_OP"},
        emit_event=new_signal,
    )
    created_task = None
    # Repeated heartbeats for the same signal must not launch the same probe
    # again after its previous work order has reached a terminal state.
    if (
        create_follow_up
        and isinstance(follow_up, dict)
        and existing_task is None
        and new_signal
    ):
        created_task = cc.create_task(
            session,
            space_id,
            op_slug=clean_op,
            task_kind=_clean(follow_up.get("task_kind"), 40),
            title=_clean(follow_up.get("title"), 200),
            target_path=_clean(follow_up.get("target_path"), 200),
            goal=_clean(follow_up.get("goal"), 4000),
            expected_signal=_clean(follow_up.get("expected_signal"), 500),
            abort_rule=_clean(follow_up.get("abort_rule"), 500),
            source_report_id=UUID(str(persisted["id"])),
            target_agent_id=probe_agent_id(clean_op),
            priority=int(report["priority"]),
            approval_status="not_required",
            status="queued",
            created_by=supervisor_id,
            focus_op_slug=clean_op,
            scope_policy="STRICT_OP",
        )
    return {
        "op_slug": clean_op,
        "report": persisted,
        "task": created_task,
        "existing_task_id": str(existing_task.id) if existing_task else None,
    }


def process_one_supervisor_cycle(
    engine,
    *,
    space_id: UUID | None = None,
    op_slug: str | None = None,
    force: bool = False,
) -> bool:
    """Process one op supervisor cycle for the maintenance worker."""
    with Session(engine) as session, session.begin():
        target = op_slug
        # Rotate across all spaces and all ops.  Selecting the first Space
        # would starve every other workspace because the worker invokes this
        # seam once per loop without a space argument.
        latest_report_at = (
            select(func.max(CommandCenterReport.created_at))
            .where(
                CommandCenterReport.space_id == OpState.space_id,
                CommandCenterReport.op_slug == OpState.op_slug,
                CommandCenterReport.source_role == SUPERVISOR_ROLE,
            )
            .correlate(OpState)
            .scalar_subquery()
        )
        state_stmt = select(OpState.space_id, OpState.op_slug).where(
            OpState.space_id.is_not(None)
        )
        if space_id is not None:
            state_stmt = state_stmt.where(OpState.space_id == space_id)
        if target:
            state_stmt = state_stmt.where(OpState.op_slug == target)
        if not force:
            now = _now()
            due_at = now - SUPERVISOR_COOLDOWN
            state_stmt = state_stmt.where(
                latest_report_at.is_(None) | (latest_report_at <= due_at),
                active_op_exists_clause(now),
            )
        candidate = session.execute(
            state_stmt.order_by(
                latest_report_at.is_(None).desc(),
                latest_report_at.asc(),
                OpState.updated_at.asc(),
                OpState.space_id.asc(),
                OpState.op_slug.asc(),
            ).limit(1)
        ).first()
        if candidate is None:
            return False
        space_id, target = candidate
        if not target:
            return False
        result = run_supervisor_for_op(
            session, space_id, target, force=force, create_follow_up=True
        )
        return result is not None


__all__ = [
    "ACTIVE_PROBE_WINDOW",
    "active_op_exists_clause",
    "build_supervisor_report",
    "op_has_active_work",
    "process_one_supervisor_cycle",
    "probe_agent_id",
    "run_supervisor_for_op",
    "should_emit_report",
    "supervisor_agent_id",
]
