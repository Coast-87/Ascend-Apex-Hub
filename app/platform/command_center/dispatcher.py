"""Durable dispatcher for approved Command Center tasks.

The dispatcher is intentionally small at its public seam. It claims one queued
task, selects a concrete adapter, and records the first execution heartbeat
through the Command Center task state machine. Probe work is connected to the
existing probe ledger, while experiment work is handed to the existing bucket
workflow.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import String, and_, or_, select
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.platform import command_center as cc
from app.platform import probes
from app.platform.command_center.supervisor import probe_agent_id
from app.platform.models import (
    CommandCenterTask,
    CommanderDirective,
    ExperimentRun,
    OpState,
    ProbeFact,
    ProbeRecord,
)

logger = logging.getLogger(__name__)


def classify_task_kind(task_kind: str, title: str = "", goal: str = "") -> str:
    """V1 routes only explicit types. Descriptions never authorize execution."""
    from app.platform.probe_protocol import kind, legacy_mode

    mode = legacy_mode(task_kind)
    if mode == "device_measurement":
        return "probe"
    if mode in {"review_only", "plan_only", "local_analysis", "historical_import"}:
        return "collect_evidence"
    if mode == "verification":
        return "verify"
    if kind(task_kind) in {
        "run_experiment",
        "experiment",
        "candidate",
        "submit_candidate",
    }:
        return "experiment"
    return "manual"


def build_probe_request(task: dict[str, Any] | CommandCenterTask) -> dict[str, Any]:
    """Derive a bounded probe reservation request from a command task."""
    get = (
        task.get
        if isinstance(task, dict)
        else lambda key, default=None: getattr(task, key, default)
    )
    task_kind = (
        str(get("task_kind", "") or "")
        .strip()
        .lower()
        .replace("-", "_")
        .replace(" ", "_")
    )
    kind = task_kind if task_kind in probes.VALID_PROBE_KINDS else "hidden_score"
    target_signature = str(
        get("target_path", "")
        or get("target_signature", "")
        or get("title", "")
        or get("goal", "")
    ).strip()
    if not target_signature:
        raise ApiError(422, "INVALID_PROBE_SIGNATURE", "探针任务缺少 target_signature")
    request: dict[str, Any] = {
        "op_slug": str(get("op_slug", "") or "").strip(),
        "probe_kind": kind,
        "target_signature": target_signature[:150],
        "hypothesis": str(get("hypothesis", "") or get("goal", "") or "").strip()[:400],
        "mechanism_tags": list(
            get("mechanism_tags_json", None) or get("mechanism_tags", None) or []
        )[:6],
        "author_name": str(get("target_agent_id", "") or "probe-agent")[:80],
    }
    # Dialogue execution mirrors REQUEST_PROBE directives into task.result_json.
    # Carry the legacy id through so reserve_probe can enforce that the old
    # directive is still active and retain a durable cross-ledger association.
    legacy_id = get("directive_id", None)
    result_json = get("result_json", None)
    if not legacy_id and isinstance(result_json, dict):
        legacy_id = result_json.get("legacy_directive_id") or result_json.get(
            "directive_id"
        )
    if legacy_id:
        try:
            request["directive_id"] = UUID(str(legacy_id))
        except (TypeError, ValueError, AttributeError) as error:
            raise ApiError(
                422, "INVALID_DIRECTIVE_ID", "任务携带的旧指令 ID 无效"
            ) from error
    return request


def _claim_next_task(
    session: Session, *, task_id: UUID | None = None
) -> CommandCenterTask | None:
    stmt = select(CommandCenterTask).where(
        CommandCenterTask.status == "queued",
        CommandCenterTask.approval_status.in_(("approved", "not_required")),
        CommandCenterTask.result_json["handoff"].as_string().is_(None),
    )
    if task_id is not None:
        stmt = stmt.where(CommandCenterTask.id == task_id)
    return session.scalar(
        stmt.order_by(
            CommandCenterTask.priority.desc(), CommandCenterTask.created_at.asc()
        )
        .with_for_update(skip_locked=True)
        .limit(1)
    )


def _dispatch_probe(session: Session, task: CommandCenterTask) -> dict[str, Any]:
    request = build_probe_request(task)
    result = probes.reserve_probe(session, task.space_id, **request)
    probe = (
        result.get("probe")
        or result.get("existing_record")
        or result.get("in_flight_record")
    )
    return {
        "adapter": "probe-ledger",
        "action": result.get("action"),
        "probe": probe,
        "message": result.get("message", ""),
        **(
            {"directive_id": str(request["directive_id"])}
            if request.get("directive_id") is not None
            else {}
        ),
    }


def _link_probe_to_task(task: CommandCenterTask, result: dict[str, Any]) -> None:
    """Persist the probe id on the task so completion can close the same work order."""
    updates: dict[str, Any] = {}
    if result.get("directive_id"):
        updates["directive_id"] = result["directive_id"]
    probe = result.get("probe")
    if not isinstance(probe, dict) or not probe.get("id"):
        if updates:
            task.result_json = {**dict(task.result_json or {}), **updates}
        return
    result["probe_id"] = str(probe["id"])
    task.result_json = {
        **dict(task.result_json or {}),
        "probe_id": str(probe["id"]),
        "probe_status": probe.get("status"),
        "probe_action": result.get("action"),
        **updates,
    }


def _linked_probe_condition():
    return or_(
        CommandCenterTask.result_json["probe_id"].as_string()
        == ProbeRecord.id.cast(String),
        CommandCenterTask.result_json["probe"]["id"].as_string()
        == ProbeRecord.id.cast(String),
    )


def _finish_probe_task(
    session: Session,
    task: CommandCenterTask,
    record: ProbeRecord,
    *,
    agent_id: str,
) -> None:
    if task.status == "queued":
        cc.ack_task(
            session, task.space_id, task.id, agent_id=agent_id, op_slug=task.op_slug
        )
    report = distill_probe_report(session, task.space_id, record.id, actor_id=agent_id)
    result = {
        "probe_id": str(record.id),
        "probe_status": record.status,
        "acceptance": "pending",
        "distillation_report_id": report["id"],
    }
    evidence_refs = [str(record.id), report["id"]]
    measured = record.status == "completed" and cc._probe_has_evidence(session, record)
    if measured:
        status, summary = "waiting_evidence", "实测证据已回流"
    elif record.status == "failed":
        status, summary = "failed", "探针执行失败"
    else:
        status = "blocked"
        summary = (
            "探针已取消"
            if record.status == "cancelled"
            else "探针完成记录缺少可核验的实测证据"
        )
    cc.report_task_result(
        session,
        task.space_id,
        task.id,
        result=result,
        status=status,
        agent_id=agent_id,
        op_slug=task.op_slug,
        summary=summary,
        evidence_refs=evidence_refs,
        failure_reason=summary if not measured else "",
    )
    cc._set_presence(
        session,
        task.space_id,
        agent_id=agent_id,
        role="probe_analyst",
        op_slug=task.op_slug,
        status="reporting" if measured else "blocked",
        last_report=summary,
        blocked_reason="" if measured else summary,
    )


def close_linked_probe_tasks(
    session: Session, space_id: UUID, record: ProbeRecord, *, actor_name: str
) -> None:
    """Close only linked work. Locked rows are recovered by the worker."""
    if record.status not in {"completed", "failed", "cancelled"}:
        return
    task_ids = session.scalars(
        select(CommandCenterTask.id)
        .where(
            CommandCenterTask.space_id == space_id,
            CommandCenterTask.op_slug == record.op_slug,
            CommandCenterTask.approval_status.in_(("approved", "not_required")),
            CommandCenterTask.status.in_(
                ("queued", "acknowledged", "running", "waiting_evidence")
            ),
            or_(
                CommandCenterTask.result_json["probe_id"].as_string() == str(record.id),
                CommandCenterTask.result_json["probe"]["id"].as_string()
                == str(record.id),
            ),
        )
        .with_for_update(skip_locked=True)
    ).all()
    for task_id in task_ids:
        try:
            with session.begin_nested():
                task = session.get(CommandCenterTask, task_id)
                _finish_probe_task(
                    session,
                    task,
                    record,
                    agent_id=task.target_agent_id or probe_agent_id(record.op_slug),
                )
        except Exception:
            logger.exception(
                "Probe %s could not close task %s (%s)", record.id, task_id, actor_name
            )


def _reconcile_one_probe_task(session: Session) -> bool:
    found = session.execute(
        select(CommandCenterTask, ProbeRecord)
        .join(
            ProbeRecord,
            and_(
                ProbeRecord.space_id == CommandCenterTask.space_id,
                ProbeRecord.op_slug == CommandCenterTask.op_slug,
                _linked_probe_condition(),
            ),
        )
        .where(
            CommandCenterTask.status.in_(
                ("queued", "acknowledged", "running", "waiting_evidence")
            ),
            CommandCenterTask.approval_status.in_(("approved", "not_required")),
            CommandCenterTask.result_json["acceptance"].as_string().is_(None),
            ProbeRecord.status.in_(("completed", "failed", "cancelled")),
        )
        .order_by(CommandCenterTask.updated_at.asc())
        .with_for_update(of=CommandCenterTask, skip_locked=True)
        .limit(1)
    ).first()
    if found is None:
        return False
    task, record = found
    _finish_probe_task(
        session,
        task,
        record,
        agent_id=task.target_agent_id or probe_agent_id(task.op_slug),
    )
    return True


def _collect_existing_evidence(
    session: Session, task: CommandCenterTask, *, agent_id: str
) -> None:
    records = list(
        session.scalars(
            select(ProbeRecord)
            .where(
                ProbeRecord.space_id == task.space_id,
                ProbeRecord.op_slug == task.op_slug,
                ProbeRecord.status == "completed",
                or_(ProbeRecord.score.is_not(None), ProbeRecord.est_hid.is_not(None)),
            )
            .order_by(ProbeRecord.reported_at.desc().nulls_last())
            .limit(5)
        )
    )
    if not records:
        cc.report_task_result(
            session,
            task.space_id,
            task.id,
            status="blocked",
            agent_id=agent_id,
            op_slug=task.op_slug,
            summary="本题没有可用于复核的完结测量，需补充复现实验",
        )
        return
    refs = [str(record.id) for record in records]
    report = cc.ingest_report(
        session,
        task.space_id,
        op_slug=task.op_slug,
        source_role="probe_analyst",
        source_agent_id=agent_id,
        report_kind="evidence_collection",
        summary="已汇总本题近期探针实测数据，等待监督验收",
        facts=[
            {
                "probe_id": str(record.id),
                "score": record.score,
                "est_hid": record.est_hid,
            }
            for record in records
        ],
        evidence_refs=refs,
    )
    cc.report_task_result(
        session,
        task.space_id,
        task.id,
        status="waiting_evidence",
        agent_id=agent_id,
        op_slug=task.op_slug,
        summary=report["summary"],
        evidence_refs=refs + [report["id"]],
        result={
            "distillation_report_id": report["id"],
            "adapter": "evidence_collection",
        },
    )


def _probe_dispatch_outcome(result: dict[str, Any]) -> tuple[str, str, str]:
    action = str(result.get("action") or "").upper()
    if action in {"PROCEED", "IN_FLIGHT_WAIT", "DUPLICATE_REUSED"}:
        return "waiting_evidence", "等待同题探针结果回流", ""
    detail = str(result.get("message") or "探针预约未被接受").strip()
    reason = f"探针预约未被接受（{action or 'UNKNOWN'}）：{detail[:700]}"
    return "blocked", reason, reason


def list_probe_work(
    session: Session, space_id: UUID, op_slug: str, *, kind: str
) -> list[dict[str, Any]]:
    stmt = (
        select(CommandCenterTask)
        .join(
            ProbeRecord,
            and_(
                ProbeRecord.space_id == CommandCenterTask.space_id,
                ProbeRecord.op_slug == CommandCenterTask.op_slug,
                _linked_probe_condition(),
            ),
        )
        .where(
            CommandCenterTask.space_id == space_id,
            CommandCenterTask.op_slug == op_slug,
            CommandCenterTask.status == "waiting_evidence",
            CommandCenterTask.result_json["handoff"].as_string()
            == "awaiting_probe_executor",
            ProbeRecord.status == "reserved",
            probes._active_in_flight_clause(cc._now()),
            or_(
                CommandCenterTask.expires_at.is_(None),
                CommandCenterTask.expires_at > cc._now(),
            ),
        )
        .order_by(CommandCenterTask.priority.desc(), CommandCenterTask.created_at.asc())
        .limit(20)
    )
    if kind:
        stmt = stmt.where(ProbeRecord.probe_kind == kind)
    return [cc._serialize_task(task) for task in session.scalars(stmt)]


def claim_probe_execution(
    session: Session, space_id: UUID, task_id: UUID, *, actor_id: str
) -> dict[str, Any]:
    """Give a real runner the reserved probe ID to use in its measurement flow."""
    task = session.scalar(
        select(CommandCenterTask).where(
            CommandCenterTask.space_id == space_id, CommandCenterTask.id == task_id
        )
    )
    if task is None:
        raise ApiError(404, "TASK_NOT_FOUND", "任务不存在")
    result = task.result_json or {}
    if result.get("handoff") != "awaiting_probe_executor" or not result.get("probe_id"):
        raise ApiError(409, "PROBE_NOT_CLAIMABLE", "此任务没有可领取的探针预约")
    record = session.scalar(
        select(ProbeRecord)
        .where(
            ProbeRecord.space_id == space_id,
            ProbeRecord.op_slug == task.op_slug,
            ProbeRecord.id == UUID(result["probe_id"]),
        )
        .with_for_update()
    )
    if record is None or record.status != "reserved" or record.run_id is not None:
        raise ApiError(409, "PROBE_NOT_CLAIMABLE", "探针已领取、结束或不存在")
    task = cc._load_task(session, space_id, task_id)
    if (
        classify_task_kind(task.task_kind) != "probe"
        or task.target_agent_id not in ("", actor_id, probe_agent_id(task.op_slug))
        or (task.source_report_id and task.target_path.startswith("stagnation_diag:"))
        or task.approval_status not in ("approved", "not_required")
        or not probes._is_in_flight_record(record, cc._now())
    ):
        raise ApiError(409, "PROBE_NOT_CLAIMABLE", "探针授权或预约已失效")
    directive_id = (task.result_json or {}).get("legacy_directive_id")
    if directive_id:
        directive = session.get(CommanderDirective, UUID(str(directive_id)))
        if (
            not directive
            or directive.space_id != space_id
            or directive.op_slug != task.op_slug
            or directive.status != "active"
        ):
            raise ApiError(409, "PROBE_NOT_CLAIMABLE", "关联授权已撤销")
    if task.status != "waiting_evidence" or (
        task.expires_at is not None and task.expires_at <= cc._now()
    ):
        raise ApiError(409, "PROBE_NOT_CLAIMABLE", "探针任务已过期或不再等待执行")
    state = session.scalar(
        select(OpState).where(
            OpState.space_id == space_id, OpState.op_slug == task.op_slug
        )
    )
    if state is not None and state.bench_mode == "HALT_FOR_HUMAN":
        raise ApiError(409, "PROBE_NOT_CLAIMABLE", "本题已暂停等待人工处理")
    record.status = "running"
    record.author_name = actor_id[:80]
    record.raw_metrics_json = {
        **(record.raw_metrics_json or {}),
        "_author_agent_id": actor_id,
    }
    task.target_agent_id = actor_id
    return cc.report_task_result(
        session,
        space_id,
        task.id,
        status="running",
        agent_id=actor_id,
        op_slug=task.op_slug,
        result={"handoff": "probe_executor_claimed", "probe_status": "running"},
        summary="执行者已领取本题探针",
    )


def distill_probe_report(
    session: Session,
    space_id: UUID,
    probe_id: UUID,
    *,
    actor_id: str = "probe-analyst",
) -> dict[str, Any]:
    """Turn one completed probe record into a bounded supervisor-facing report."""
    record = session.scalar(
        select(ProbeRecord).where(
            ProbeRecord.space_id == space_id,
            ProbeRecord.id == probe_id,
        )
    )
    if record is None:
        raise ApiError(404, "PROBE_NOT_FOUND", "探针记录不存在")
    if record.status not in {"completed", "failed", "cancelled"}:
        raise ApiError(409, "PROBE_NOT_FINAL", "探针尚未完成，不能生成分析报告")
    summary = record.conclusion or (
        f"探针 {record.target_signature} 状态为 {record.status}"
    )
    facts = []
    if record.score is not None:
        facts.append(f"score={record.score:.4f}")
    if record.est_hid is not None:
        facts.append(f"est_hid={record.est_hid:.4f}")
    probe_facts = list(
        session.scalars(
            select(ProbeFact)
            .where(
                ProbeFact.space_id == space_id,
                ProbeFact.probe_record_id == record.id,
                ProbeFact.status.in_(("verified", "pinned")),
            )
            .order_by(ProbeFact.created_at.asc())
            .limit(12)
        ).all()
    )
    facts.extend(fact.fact_text for fact in probe_facts)
    report = cc.ingest_report(
        session,
        space_id,
        source_role="probe_analyst",
        source_agent_id=actor_id,
        op_slug=record.op_slug,
        report_kind="probe_distillation",
        summary=summary,
        facts=facts,
        evidence_refs=[str(record.id)],
        confidence="medium",
        priority=60,
        agent_status="reporting",
        metadata={
            "probe_id": str(record.id),
            "target_signature": record.target_signature,
            "status": record.status,
            "is_noise_only": bool(record.is_noise_only),
        },
    )
    return report


_RUN_VERIFIED_DECISIONS = frozenset({"promoted", "promoted_main"})
_RUN_FAILED_DECISIONS = frozenset(
    {
        "gate_failed",
        "probe_rejected",
        "rolled_back",
        "main_no_gain",
        "no_gain",
        "canceled",
    }
)
_RUN_TERMINAL_DECISIONS = _RUN_VERIFIED_DECISIONS | _RUN_FAILED_DECISIONS


def close_linked_command_task(
    session: Session,
    space_id: UUID,
    run: ExperimentRun,
    *,
    actor_id: str = "dispatcher",
) -> bool:
    """Close a CommandCenterTask strictly bound to ``run.command_task_id`` + ``run.id``."""
    task_id = getattr(run, "command_task_id", None)
    if task_id is None or run.decision not in _RUN_TERMINAL_DECISIONS:
        return False
    task = session.scalar(
        select(CommandCenterTask)
        .where(
            CommandCenterTask.space_id == space_id,
            CommandCenterTask.id == task_id,
            CommandCenterTask.op_slug == run.op_slug,
            CommandCenterTask.status.in_(
                ("queued", "acknowledged", "running", "waiting_evidence")
            ),
        )
        .with_for_update(skip_locked=True)
    )
    if task is None:
        return False
    agent = task.target_agent_id or run.agent_id or actor_id
    if classify_task_kind(task.task_kind) != "experiment":
        return False
    if task.status == "queued":
        cc.ack_task(session, space_id, task.id, agent_id=agent, op_slug=task.op_slug)
    passed = run.decision in _RUN_VERIFIED_DECISIONS
    summary = (
        f"单变量实验 run={str(run.id)[:8]} 已晋升（score={run.probe_median_score or 'N/A'}）"
        if passed
        else f"单变量实验 run={str(run.id)[:8]} 结束（{run.decision}）：{(run.fail_reason or '')[:160]}"
    )
    cc.report_task_result(
        session,
        space_id,
        task.id,
        result={"run_id": str(run.id), "decision": run.decision},
        status="waiting_evidence" if passed else "failed",
        agent_id=agent,
        op_slug=task.op_slug,
        summary=summary,
        evidence_refs=[str(run.id)],
        failure_reason="" if passed else summary,
    )
    if passed:
        cc.verify_task(
            session,
            space_id,
            task.id,
            passed=True,
            actor_id=actor_id,
            op_slug=task.op_slug,
            summary=summary,
            evidence_refs=[str(run.id)],
        )
    return True


def _reconcile_one_order_task(session: Session) -> bool:
    runs = session.scalars(
        select(ExperimentRun)
        .join(
            CommandCenterTask,
            CommandCenterTask.id == ExperimentRun.command_task_id,
        )
        .where(
            CommandCenterTask.space_id == ExperimentRun.space_id,
            CommandCenterTask.op_slug == ExperimentRun.op_slug,
            CommandCenterTask.approval_status.in_(("approved", "not_required")),
            CommandCenterTask.status.in_(
                ("queued", "acknowledged", "running", "waiting_evidence")
            ),
            ExperimentRun.decision.in_(tuple(_RUN_TERMINAL_DECISIONS)),
        )
        .order_by(CommandCenterTask.updated_at.asc(), ExperimentRun.updated_at.asc())
        .with_for_update(of=CommandCenterTask, skip_locked=True)
        .limit(10)
    ).all()
    for run in runs:
        try:
            with session.begin_nested():
                if close_linked_command_task(session, run.space_id, run):
                    return True
        except Exception as exc:
            logger.exception(
                "Order reconciliation failed for run %s (task %s)",
                run.id,
                getattr(run, "command_task_id", None),
            )
            # Push poison-pill row to the back of the queue and block after 5 failed attempts
            try:
                with session.begin_nested():
                    task = session.get(CommandCenterTask, run.command_task_id)
                    if task is not None:
                        res_meta = dict(task.result_json or {})
                        attempts = int(res_meta.get("reconcile_attempts") or 0) + 1
                        res_meta["reconcile_attempts"] = attempts
                        res_meta["reconcile_last_error"] = str(exc)[:240]
                        res_meta["reconcile_failed_at"] = cc._now().isoformat()
                        task.result_json = res_meta
                        task.updated_at = cc._now()
                        if attempts >= 5:
                            cc._transition_task(
                                session,
                                task,
                                "blocked",
                                actor_id="dispatcher",
                                reason=f"工单核销连续失败 {attempts} 次：{str(exc)[:180]}",
                            )
            except Exception:
                logger.exception(
                    "Failed to record reconciliation backoff for task %s",
                    getattr(run, "command_task_id", None),
                )
    return False


STALE_PROBE_HANDOFF_TTL = timedelta(hours=2)


def _reap_one_stale_active_task(session: Session) -> bool:
    """Expire active tasks past expires_at or unclaimed awaiting_probe_executor tasks (>2h)."""
    now = cc._now()
    stale_probe_cutoff = now - STALE_PROBE_HANDOFF_TTL
    stale = session.scalar(
        select(CommandCenterTask)
        .where(
            CommandCenterTask.status.in_(
                ("proposed", "queued", "acknowledged", "waiting_evidence")
            ),
            or_(
                and_(
                    CommandCenterTask.expires_at.is_not(None),
                    CommandCenterTask.expires_at <= now,
                ),
                and_(
                    CommandCenterTask.status == "waiting_evidence",
                    CommandCenterTask.result_json["handoff"].as_string()
                    == "awaiting_probe_executor",
                    CommandCenterTask.updated_at <= stale_probe_cutoff,
                ),
            ),
        )
        .order_by(CommandCenterTask.updated_at.asc())
        .with_for_update(skip_locked=True)
        .limit(1)
    )
    if stale is None:
        return False
    reason = (
        "探针任务超过 2 小时无人认领，已自动超时释放"
        if (stale.result_json or {}).get("handoff") == "awaiting_probe_executor"
        and (stale.expires_at is None or stale.expires_at > now)
        else "任务已超过有效期，自动超时释放"
    )
    cc._transition_task(
        session,
        stale,
        "expired",
        actor_id="dispatcher",
        reason=reason,
    )
    res_meta = dict(stale.result_json or {})
    linked_probe_id = res_meta.get("probe_id") or (
        res_meta.get("probe", {}).get("id")
        if isinstance(res_meta.get("probe"), dict)
        else None
    )
    if linked_probe_id:
        try:
            probe_row = session.scalar(
                select(ProbeRecord)
                .where(
                    ProbeRecord.space_id == stale.space_id,
                    ProbeRecord.id == UUID(str(linked_probe_id)),
                    ProbeRecord.status == "reserved",
                    ProbeRecord.run_id.is_(None),
                )
                .with_for_update(skip_locked=True)
            )
            if probe_row is not None:
                probe_row.status = "cancelled"
                probe_row.conclusion = reason[:600]
                probe_row.updated_at = now
        except (ValueError, TypeError):
            pass
    linked_dir_id = res_meta.get("legacy_directive_id") or res_meta.get("directive_id")
    if linked_dir_id:
        try:
            dir_row = session.scalar(
                select(CommanderDirective)
                .where(
                    CommanderDirective.space_id == stale.space_id,
                    CommanderDirective.id == UUID(str(linked_dir_id)),
                    CommanderDirective.status == "pending_approval",
                )
                .with_for_update(skip_locked=True)
            )
            if dir_row is not None:
                dir_row.status = "revoked"
                crit = dict(dir_row.criteria_json or {})
                crit["auto_revoked_reason"] = reason[:200]
                crit["auto_revoked_at"] = now.isoformat()
                dir_row.criteria_json = crit
                dir_row.updated_at = now
                if dir_row.ticket_id is not None:
                    session.flush()
                    from app.platform.models import SupervisorTicket

                    still_pending = session.scalar(
                        select(CommanderDirective.id)
                        .where(
                            CommanderDirective.space_id == stale.space_id,
                            CommanderDirective.ticket_id == dir_row.ticket_id,
                            CommanderDirective.status == "pending_approval",
                        )
                        .limit(1)
                    )
                    if still_pending is None:
                        parent_ticket = session.scalar(
                            select(SupervisorTicket)
                            .where(
                                SupervisorTicket.space_id == stale.space_id,
                                SupervisorTicket.id == dir_row.ticket_id,
                                SupervisorTicket.status == "pending_approval",
                            )
                            .with_for_update(skip_locked=True)
                        )
                        if parent_ticket is not None:
                            parent_ticket.status = "resolved"
                            parent_ticket.updated_at = now
        except (ValueError, TypeError):
            pass
    return True


def dispatch_one_command_center_task(engine, *, task_id: UUID | None = None) -> bool:
    """Claim and dispatch one queued task. Return False when no task is ready."""
    with Session(engine) as session, session.begin():
        if task_id is None and (
            _reap_one_stale_active_task(session)
            or _reconcile_one_probe_task(session)
            or _reconcile_one_order_task(session)
        ):
            return True
        task = _claim_next_task(session, task_id=task_id)
        if task is None:
            return False
        if task.expires_at is not None and task.expires_at <= cc._now():
            cc._transition_task(
                session, task, "expired", actor_id="dispatcher", reason="任务已过期"
            )
            return True
        kind = classify_task_kind(task.task_kind, task.title, task.goal)
        # Old, queued stagnation advice carries an explicit read-only target.
        if task.source_report_id and task.target_path.startswith("stagnation_diag:"):
            kind = "collect_evidence"
        agent_id = task.target_agent_id or (
            probe_agent_id(task.op_slug) if kind == "probe" else "dispatcher"
        )
        state = session.scalar(
            select(OpState).where(
                OpState.space_id == task.space_id, OpState.op_slug == task.op_slug
            )
        )
        legacy_id = (task.result_json or {}).get("legacy_directive_id")
        if legacy_id:
            directive = session.get(CommanderDirective, UUID(str(legacy_id)))
            if (
                directive is None
                or directive.space_id != task.space_id
                or directive.op_slug != task.op_slug
                or directive.status != "active"
            ):
                cc._transition_task(
                    session,
                    task,
                    "blocked",
                    actor_id="dispatcher",
                    reason="关联指令未激活或已撤回",
                )
                return True
        if state is not None and state.bench_mode == "HALT_FOR_HUMAN":
            cc._transition_task(
                session,
                task,
                "blocked",
                actor_id="dispatcher",
                reason="本题等待人工处理",
            )
            return True
        if kind not in {"probe", "collect_evidence"}:
            task.result_json = {
                **(task.result_json or {}),
                "handoff": "awaiting_executor",
                "adapter": kind,
                "summary": "等待执行者领取，实验须通过正常工作流申请租约并提交候选",
            }
            cc._record_task_event(
                session,
                task,
                previous=task.status,
                actor_id="dispatcher",
                reason=task.result_json["summary"],
            )
            return True

        try:
            with session.begin_nested():
                cc.ack_task(
                    session,
                    task.space_id,
                    task.id,
                    agent_id=agent_id,
                    op_slug=task.op_slug,
                    focus_op_slug=task.op_slug,
                )
                if kind == "collect_evidence":
                    _collect_existing_evidence(session, task, agent_id=agent_id)
                    return True
                result = _dispatch_probe(session, task)
                _link_probe_to_task(task, result)
                record = (
                    session.get(
                        ProbeRecord, UUID(result["probe_id"]), with_for_update=True
                    )
                    if result.get("probe_id")
                    else None
                )
                if record is not None and record.status in {
                    "completed",
                    "failed",
                    "cancelled",
                }:
                    _finish_probe_task(session, task, record, agent_id=agent_id)
                    return True
                result_status, summary, failure = _probe_dispatch_outcome(result)
                if result_status == "waiting_evidence" and record is None:
                    result_status = "blocked"
                    summary = failure = "探针预约未返回可关联的记录"
                if result.get("action") == "PROCEED" and record is not None:
                    result["handoff"] = "awaiting_probe_executor"
                    summary = "探针已预约，等待执行者领取"
                cc.report_task_result(
                    session,
                    task.space_id,
                    task.id,
                    result=result,
                    status=result_status,
                    agent_id=agent_id,
                    op_slug=task.op_slug,
                    summary=summary,
                    failure_reason=failure,
                )
        except ApiError as error:
            cc._transition_task(
                session, task, "blocked", actor_id="dispatcher", reason=error.message
            )
    return True


__all__ = [
    "build_probe_request",
    "classify_task_kind",
    "close_linked_command_task",
    "distill_probe_report",
    "close_linked_probe_tasks",
    "dispatch_one_command_center_task",
]
