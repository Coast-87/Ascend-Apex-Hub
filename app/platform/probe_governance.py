"""Server-side probe overview, governance status, rollout modes, and research scope discovery."""

from __future__ import annotations

import os
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import batched
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import func, or_, select, tuple_
from sqlalchemy.orm import Session, load_only

from app.auth import Principal
from app.errors import ApiError
from app.platform import (
    material_policy,
    probe_acceptance,
    probe_budget,
    probe_guidance,
    probe_plans,
    probe_protocol,
    skill_engine,
)
from app.platform.models import (
    CommandCenterTask,
    JudgeSubmission,
    JudgeSubmitter,
    OpConfig,
    ProbeAttempt,
    ProbeEvent,
    ResearchEntry,
)
from app.platform.probe_plans import OPEN, Ledger, digest

GOVERNANCE_TASK_ID = UUID("00000000-0000-4000-8000-00000000a110")
VALID_ROLLOUT_MODES = ("legacy", "observe", "enforce")


def _require_maintainer(principal: Principal) -> None:
    if "maintainer:write" not in principal.scopes:
        raise ApiError(403, "MAINTAINER_REQUIRED", "仅维护者可访问或修改探针治理配置")


def list_research_scopes(
    session: Session,
    space_id: UUID,
    *,
    op_slug: str | None = None,
) -> dict[str, Any]:
    """Return real research scopes present in DB plus deployment defaults if explicitly configured.

    Never fabricates platform, competition_id, or problem_id when missing.
    """
    stmt = (
        select(
            ResearchEntry.scope_json,
            func.count(ResearchEntry.id).label("entry_count"),
            func.max(ResearchEntry.available_at).label("latest_available_at"),
        )
        .where(ResearchEntry.space_id == space_id)
        .group_by(ResearchEntry.scope_json)
    )
    rows = session.execute(stmt).all()
    scopes: list[dict[str, Any]] = []
    for scope_json, entry_count, latest_available_at in rows:
        if not isinstance(scope_json, dict):
            continue
        if op_slug and scope_json.get("op_slug") != op_slug:
            continue
        scopes.append(
            {
                "scope": {
                    "platform": scope_json.get("platform"),
                    "competition_id": scope_json.get("competition_id"),
                    "problem_id": scope_json.get("problem_id"),
                    "op_slug": scope_json.get("op_slug"),
                },
                "entry_count": int(entry_count or 0),
                "latest_available_at": latest_available_at.isoformat()
                if latest_available_at
                else None,
            }
        )
    scopes.sort(
        key=lambda item: (
            str(item["scope"].get("op_slug") or ""),
            str(item["scope"].get("problem_id") or ""),
            str(item["scope"].get("platform") or ""),
        )
    )

    op_stmt = select(OpConfig).where(OpConfig.space_id == space_id)
    if op_slug:
        op_stmt = op_stmt.where(OpConfig.op_slug == op_slug)
    op_identities: list[dict[str, Any]] = []
    dep_platform = (os.getenv("APEX_RESEARCH_PLATFORM") or "").strip() or None
    dep_comp = (os.getenv("APEX_RESEARCH_COMPETITION_ID") or "").strip() or None
    for cfg in session.scalars(op_stmt.order_by(OpConfig.op_slug)):
        pid = str(cfg.problem_id).strip() if cfg.problem_id is not None else None
        complete = bool(dep_platform and dep_comp and pid)
        op_identities.append(
            {
                "op_slug": cfg.op_slug,
                "problem_id": pid,
                "platform": dep_platform,
                "competition_id": dep_comp,
                "identity_complete": complete,
            }
        )
    return {
        "scopes": scopes,
        "op_identities": op_identities,
        "deployment_scope_configured": bool(dep_platform and dep_comp),
    }


def _active_budget_limits(
    session: Session, space_id: UUID, period: str
) -> list[dict[str, Any]]:
    rows = session.scalars(
        select(ProbeEvent)
        .where(
            ProbeEvent.space_id == space_id,
            ProbeEvent.kind == "limit",
        )
        .order_by(ProbeEvent.created_at.desc())
    ).all()
    out: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for r in rows:
        p = r.payload if isinstance(r.payload, dict) else {}
        if p.get("period") != period:
            continue
        if r.event_key in seen_keys:
            continue
        seen_keys.add(r.event_key)
        out.append(
            {
                "event_key": r.event_key,
                "level": str(p.get("level") or ""),
                "key": str(p.get("key") or ""),
                "period": period,
                "limit": int(p.get("limit", 0)),
                "unit": "attempts",
                "set_at": r.created_at.isoformat() if r.created_at else None,
            }
        )
    return out


@dataclass
class _OverviewReviews:
    """Read-only, request-scoped lookup for the same acceptance checks as Ledger."""

    db: Session
    space: UUID
    task: UUID
    by_key: dict[tuple[str, str], ProbeEvent]
    _state_cache: dict[str, set[str]]

    def find(self, kind, *key):
        return self.by_key.get((kind, digest(*key)))


def probe_overview(
    session: Session,
    principal: Principal,
    *,
    op_slug: str | None = None,
) -> dict[str, Any]:
    """Server-computed view of probe protocol tasks, per-question review, and unit-separated budgets."""
    now = probe_plans.utcnow()
    period = now.date().isoformat()
    space_id = principal.space_id

    # 1. Protocol tasks visible to principal
    latest_revisions = (
        select(ProbeEvent.task_id, func.max(ProbeEvent.revision))
        .where(ProbeEvent.space_id == space_id, ProbeEvent.kind == "save")
        .group_by(ProbeEvent.task_id)
    )
    plan_key = tuple_(ProbeEvent.task_id, ProbeEvent.revision)
    saves = select(ProbeEvent).where(
        ProbeEvent.space_id == space_id,
        ProbeEvent.kind == "save",
        plan_key.in_(latest_revisions),
    )
    if "maintainer:write" not in principal.scopes:
        # A non-owner needs a permit for this exact revision. Skip unrelated
        # tasks, then recheck expiry and revocation via authorize_reader below.
        permitted_plans = select(ProbeEvent.task_id, ProbeEvent.revision).where(
            ProbeEvent.space_id == space_id,
            ProbeEvent.kind == "permit",
            ProbeEvent.payload["actor_id"].astext == str(principal.agent_id),
        )
        saves = saves.where(
            or_(
                ProbeEvent.actor_id == principal.agent_id, plan_key.in_(permitted_plans)
            )
        )
    save_rows = session.scalars(saves.order_by(ProbeEvent.task_id)).all()
    latest_by_task = {row.task_id: row for row in save_rows}

    visible: dict[UUID, probe_protocol.Save] = {}
    for task_id, save_row in latest_by_task.items():
        try:
            Ledger(session, principal, task_id).authorize_reader(save_row)
        except ApiError:
            continue
        doc_raw = (
            save_row.payload.get("document")
            if isinstance(save_row.payload, dict)
            else None
        )
        if not isinstance(doc_raw, dict):
            continue
        try:
            save_cmd = probe_protocol.Save.model_validate(doc_raw)
        except Exception:
            continue
        task_op = save_cmd.brief.scope.op_slug
        if op_slug and task_op != op_slug:
            continue
        visible[task_id] = save_cmd

    command_task_ids: list[UUID] = []
    for task_id in visible:
        row = latest_by_task[task_id]
        ctid = (
            row.payload.get("command_task_id")
            if isinstance(row.payload, dict)
            else None
        )
        if ctid:
            try:
                command_task_ids.append(UUID(str(ctid)))
            except ValueError:
                pass
    cc_tasks = {
        t.id: t
        for ids in batched(command_task_ids, 1000)
        for t in session.scalars(
            select(CommandCenterTask).where(
                CommandCenterTask.space_id == space_id, CommandCenterTask.id.in_(ids)
            )
        )
    }

    # Load documents only for the authorized revisions already checked above.
    by_key = {
        ("save", row.event_key): row for row in save_rows if row.task_id in visible
    }
    events = defaultdict(list)
    for tasks in batched(visible, 1000):
        revisions = [(task, latest_by_task[task].revision) for task in tasks]
        for row in session.scalars(
            select(ProbeEvent)
            .where(
                ProbeEvent.space_id == space_id,
                plan_key.in_(revisions),
                ProbeEvent.kind.in_(
                    ("stop", "permit", "claim_record", "review_claim", "withdraw_claim")
                ),
            )
            .order_by(ProbeEvent.created_at)
        ):
            by_key[row.kind, row.event_key] = row
            events[row.task_id, row.kind].append(row)

        # Claim revisions are task-wide. A successor may be recorded against a
        # historical plan. current() only needs to know whether it exists.
        revised = [task for task, revision in revisions if revision > 1]
        if revised:
            for row in session.scalars(
                select(ProbeEvent)
                .options(load_only(ProbeEvent.event_key, raiseload=True))
                .where(
                    ProbeEvent.space_id == space_id,
                    ProbeEvent.task_id.in_(revised),
                    ProbeEvent.kind == "claim_record",
                )
            ):
                by_key["claim_record", row.event_key] = row

    # Open attempts count towards both the per-plan and UTC-day totals.
    attempts = session.execute(
        probe_budget.attempts_on(space_id, period).with_only_columns(
            ProbeAttempt.task_id,
            ProbeAttempt.revision,
            ProbeAttempt.op_slug,
            ProbeAttempt.state,
        )
    ).all()
    open_counts = Counter((a.task_id, a.revision) for a in attempts if a.state in OPEN)

    tasks_out: list[dict[str, Any]] = []
    state_cache: dict[str, set[str]] = {}
    for task_id, save_cmd in visible.items():
        save_row = latest_by_task[task_id]
        task_op = save_cmd.brief.scope.op_slug
        rev = save_row.revision
        ledger = _OverviewReviews(session, space_id, task_id, by_key, state_cache)
        claim_rows = events[task_id, "claim_record"]
        review_status = probe_acceptance.progress_for_claims(
            ledger, save_cmd, claim_rows
        )

        # Check stop request vs actual stopped state for the CURRENT plan revision
        stop_events = events[task_id, "stop"]
        open_attempts = open_counts[task_id, rev]
        stop_requested = bool(stop_events)
        stop_reason = (
            (stop_events[-1].payload or {}).get("reason")
            if stop_events and isinstance(stop_events[-1].payload, dict)
            else None
        )
        stopped = stop_requested and open_attempts == 0

        # Active permits for the CURRENT plan revision
        permits: list[dict[str, Any]] = []
        for pr in reversed(events[task_id, "permit"][-10:]):
            pp = pr.payload if isinstance(pr.payload, dict) else {}
            exp_raw = pp.get("expires_at")
            is_expired = False
            if isinstance(exp_raw, str):
                try:
                    is_expired = (
                        datetime.fromisoformat(exp_raw.replace("Z", "+00:00")) <= now
                    )
                except ValueError:
                    pass
            if is_expired:
                continue
            permits.append(
                {
                    "authorization_ref": pp.get("authorization_ref"),
                    "role": pp.get("role"),
                    "revision": pr.revision,
                    "expires_at": exp_raw,
                    "limits": pp.get("limits"),
                    "external_budget": 0,
                }
            )

        # Latest claim_record details + independent review state from probe_acceptance.current
        latest_claims: dict[str, dict[str, Any]] = {}
        for cr in claim_rows:
            cp = cr.payload if isinstance(cr.payload, dict) else {}
            cid = str(cp.get("claim_id") or "")
            crev = int(cp.get("claim_revision") or 1)
            if cid and crev >= int(latest_claims.get(cid, {}).get("claim_revision", 0)):
                latest_claims[cid] = cp

        q_by_id = {q.question_id: q for q in save_cmd.brief.questions}
        claims_out: list[dict[str, Any]] = []
        for cid, cp in latest_claims.items():
            crev = int(cp.get("claim_revision") or 1)
            dec = probe_acceptance.current(ledger, task_id, cid, crev) or {}
            q_obj = q_by_id.get(str(cp.get("question_id") or ""))
            claims_out.append(
                {
                    "claim_id": cid,
                    "claim_revision": crev,
                    "question_id": cp.get("question_id"),
                    "subject": q_obj.subject if q_obj else None,
                    "attribute": q_obj.attribute if q_obj else None,
                    "value": cp.get("value"),
                    "unknown": cp.get("unknown"),
                    "value_state": dec.get("value_state")
                    or ("VALUE" if cp.get("value") else "UNKNOWN"),
                    "verdict": dec.get("verdict") or "unknown",
                    "validity": dec.get("validity") or "unknown",
                    "execution": dec.get("execution") or "unknown",
                    "grade": dec.get("grade") or "UNKNOWN",
                    "acceptance": dec.get("acceptance") or "pending",
                    "reason": dec.get("reason") or cp.get("conditions") or "",
                }
            )

        resolved_set = set(review_status.get("resolved") or [])
        confirmed_set = set(review_status.get("confirmed") or [])
        ctid_raw = (
            save_row.payload.get("command_task_id")
            if isinstance(save_row.payload, dict)
            else None
        )
        cc = None
        if ctid_raw:
            try:
                cc = cc_tasks.get(UUID(str(ctid_raw)))
            except ValueError:
                cc = None
        tasks_out.append(
            {
                "task_id": str(task_id),
                "op_slug": task_op,
                "title": cc.title if cc else save_cmd.brief.goal[:120],
                "task_status": cc.status if cc else "protocol",
                "revision": rev,
                "plan_id": save_cmd.plan.plan_id,
                "execution_mode": save_cmd.plan.execution_mode,
                "skill_version": save_cmd.plan.skill_version,
                "questions": [
                    {
                        "question_id": q.question_id,
                        "problem_type": q.problem_type,
                        "subject": q.subject,
                        "attribute": q.attribute,
                        "condition": q.condition,
                        "decision": q.decision,
                        "status": "confirmed"
                        if q.question_id in confirmed_set
                        else (
                            "accepted" if q.question_id in resolved_set else "pending"
                        ),
                    }
                    for q in save_cmd.brief.questions
                ],
                "claims": claims_out,
                "review": review_status,
                "permits": permits,
                "open_attempts": open_attempts,
                "stop_requested": stop_requested,
                "stopped": stopped,
                "stop_reason": stop_reason,
                "updated_at": save_row.created_at.isoformat()
                if save_row.created_at
                else None,
            }
        )

    tasks_out.sort(key=lambda t: str(t.get("updated_at") or ""), reverse=True)

    # 2. Unit-separated budgets: Unit A = probe_attempts (UTC day), Unit B = judge_submissions
    space_state_counts = Counter()
    state_counts = Counter()
    by_op_counts: dict[str, Counter[str]] = defaultdict(Counter)
    for a in attempts:
        space_state_counts[a.state] += 1
        if not op_slug or a.op_slug == op_slug:
            state_counts[a.state] += 1
            by_op_counts[a.op_slug][a.state] += 1

    limits = _active_budget_limits(session, space_id, period)
    space_limit = next((x["limit"] for x in limits if x["level"] == "space"), None)
    space_active_charged = (
        space_state_counts["reserved"]
        + space_state_counts["claimed"]
        + space_state_counts["uncertain"]
        + space_state_counts["consumed"]
    )
    space_available = (
        max(0, space_limit - space_active_charged) if space_limit is not None else None
    )
    if op_slug:
        op_lim_key = digest(period, "operator", op_slug)
        op_limit = next(
            (x["limit"] for x in limits if x.get("event_key") == op_lim_key), None
        )
        op_charged = (
            state_counts["reserved"]
            + state_counts["claimed"]
            + state_counts["uncertain"]
            + state_counts["consumed"]
        )
        op_available = max(0, op_limit - op_charged) if op_limit is not None else None
        if space_available is not None and op_available is not None:
            effective_available = min(space_available, op_available)
        else:
            effective_available = (
                op_available if op_available is not None else space_available
            )
    else:
        effective_available = space_available

    task_op_map = {UUID(t["task_id"]): t["op_slug"] for t in tasks_out}
    req_events = session.scalars(
        select(ProbeEvent).where(
            ProbeEvent.space_id == space_id,
            ProbeEvent.kind == "request",
        )
    ).all()
    reused_count = sum(
        1
        for ev in req_events
        if isinstance(ev.payload, dict)
        and isinstance(ev.payload.get("response"), dict)
        and ev.payload["response"].get("action") == "DUPLICATE_REUSED"
        and (not op_slug or task_op_map.get(ev.task_id) == op_slug)
    )
    failed_events = session.scalars(
        select(ProbeEvent).where(
            ProbeEvent.space_id == space_id,
            ProbeEvent.kind.in_(("move", "transition")),
        )
    ).all()
    failed_count = sum(
        1
        for ev in failed_events
        if isinstance(ev.payload, dict)
        and (
            ev.payload.get("state") in {"failed", "interrupted"}
            or ev.payload.get("reason") in {"lease_expired", "failed", "interrupted"}
        )
        and (not op_slug or task_op_map.get(ev.task_id) == op_slug)
    )

    attempt_budget = {
        "unit": "attempts",
        "period": period,
        "approved_limit": space_limit,
        "reserved": int(state_counts["reserved"]),
        "claimed": int(state_counts["claimed"]),
        "consumed": int(state_counts["consumed"]),
        "pending_reconciliation": int(state_counts["uncertain"]),
        "released": int(state_counts["released"]),
        "available": effective_available,
        "reused_count": reused_count,
        "failed_count": failed_count,
        "limits": limits,
        "by_op": {
            slug: {
                "reserved": int(c["reserved"]),
                "claimed": int(c["claimed"]),
                "consumed": int(c["consumed"]),
                "pending_reconciliation": int(c["uncertain"]),
                "released": int(c["released"]),
            }
            for slug, c in sorted(by_op_counts.items())
        },
    }

    # Unit B is distinct from the protocol's zero external runner budget.
    rules = material_policy.policy(space_id)
    lanes = {k: material_policy.enabled(rules, k) for k in ("probe", "main")}
    enrolled = (
        {
            (g.submitter.kind, g.submitter.label)
            for g in rules.subjects.values()
            if g.submitter
            and lanes[g.submitter.kind]
            and g.expires_at > datetime.now(UTC)
        }
        if rules
        else set()
    )
    submitters = session.scalars(
        select(JudgeSubmitter)
        .where(JudgeSubmitter.space_id == space_id)
        .order_by(JudgeSubmitter.kind, JudgeSubmitter.label)
    ).all()
    pending_subs_stmt = select(func.count(JudgeSubmission.id)).where(
        JudgeSubmission.space_id == space_id,
        JudgeSubmission.status == probe_budget.PENDING,
    )
    if op_slug:
        pending_subs_stmt = pending_subs_stmt.where(JudgeSubmission.op_slug == op_slug)
    pending_reconcile_subs = int(session.scalar(pending_subs_stmt) or 0)

    judge_channels = {
        "unit": "judge_submissions",
        "channels": lanes,
        "external_enabled": any(lanes.values()),
        # An open channel isn't a grant of quota. Only reserve_dispatch can decide.
        "external_budget": None if any(lanes.values()) else 0,
        "pending_reconciliation": pending_reconcile_subs,
        "submitters": [
            {
                "id": str(s.id),
                "name": s.label,
                "kind": s.kind,
                "status": s.status,
                "daily_used": probe_budget.daily_used_on(s, now),
                "daily_limit": int(s.daily_limit or 0),
                "effective_external_available": None
                if (s.kind, s.label) in enrolled
                else 0,
            }
            for s in submitters
        ],
    }

    return {
        "space_id": str(space_id),
        "op_slug": op_slug,
        "tasks": tasks_out,
        "budget": {
            "attempts": attempt_budget,
            "judge_submissions": judge_channels,
        },
        "external_enabled": False,
        "external_budget": 0,
    }


def current_rollout_mode(
    session: Session,
    space_id: UUID,
    *,
    op_slug: str | None = None,
) -> dict[str, Any]:
    """Read effective rollout mode (legacy / observe / enforce) from immutable probe_events."""
    rows = session.scalars(
        select(ProbeEvent)
        .where(
            ProbeEvent.space_id == space_id,
            ProbeEvent.task_id == GOVERNANCE_TASK_ID,
            ProbeEvent.kind == "rollout_mode",
        )
        .order_by(ProbeEvent.created_at.desc(), ProbeEvent.id.desc())
    ).all()
    space_mode = "legacy"
    op_modes: dict[str, str] = {}
    history: list[dict[str, Any]] = []
    space_set = False
    for r in rows:
        p = r.payload if isinstance(r.payload, dict) else {}
        mode = str(p.get("mode") or "legacy")
        target_op = p.get("op_slug")
        if target_op:
            if target_op not in op_modes:
                op_modes[str(target_op)] = mode
        elif not space_set:
            space_mode = mode
            space_set = True
        history.append(
            {
                "id": str(r.id),
                "mode": mode,
                "op_slug": target_op,
                "reason": p.get("reason", ""),
                "policy_version": p.get("policy_version", ""),
                "rollback_point": p.get("rollback_point"),
                "actor_id": str(r.actor_id),
                "at": r.created_at.isoformat() if r.created_at else None,
            }
        )
    effective = op_modes.get(op_slug, space_mode) if op_slug else space_mode
    return {
        "space_mode": space_mode,
        "op_modes": op_modes,
        "effective_mode": effective,
        "preserves_h10_isolation": True,
        "external_budget": 0,
        "history": history[:20],
    }


def set_rollout_mode(
    session: Session,
    principal: Principal,
    *,
    mode: str,
    op_slug: str | None = None,
    reason: str,
    policy_version: str = "h12-v1",
    rollback_point: str | None = None,
) -> dict[str, Any]:
    """Maintainer-only auditable rollout mode update. Never relaxes H10 or budget caps."""
    _require_maintainer(principal)
    clean_mode = mode.strip().lower()
    if clean_mode not in VALID_ROLLOUT_MODES:
        raise ApiError(
            422,
            "INVALID_ROLLOUT_MODE",
            f"模式必须为 {', '.join(VALID_ROLLOUT_MODES)}",
        )
    clean_reason = reason.strip()
    if not clean_reason:
        raise ApiError(422, "REASON_REQUIRED", "切换协议模式必须填写变更理由")
    clean_op = op_slug.strip() if op_slug and op_slug.strip() else None
    if clean_op:
        exists = session.scalar(
            select(OpConfig.id).where(
                OpConfig.space_id == principal.space_id,
                OpConfig.op_slug == clean_op,
            )
        )
        if not exists:
            raise ApiError(404, "OP_NOT_FOUND", f"算子 {clean_op} 不存在")

    prev = current_rollout_mode(session, principal.space_id, op_slug=clean_op)
    total_mode_events = int(
        session.scalar(
            select(func.count(ProbeEvent.id)).where(
                ProbeEvent.space_id == principal.space_id,
                ProbeEvent.task_id == GOVERNANCE_TASK_ID,
                ProbeEvent.kind == "rollout_mode",
            )
        )
        or 0
    )
    ev = ProbeEvent(
        space_id=principal.space_id,
        task_id=GOVERNANCE_TASK_ID,
        actor_id=principal.agent_id,
        revision=total_mode_events + 1,
        kind="rollout_mode",
        event_key=digest("rollout_mode", principal.space_id, uuid4()),
        payload={
            "mode": clean_mode,
            "previous_mode": prev["effective_mode"],
            "op_slug": clean_op,
            "reason": clean_reason[:500],
            "policy_version": policy_version.strip()[:64] or "h12-v1",
            "rollback_point": rollback_point.strip()[:120]
            if rollback_point and rollback_point.strip()
            else prev["effective_mode"],
            "preserves_h10_isolation": True,
            "external_budget": 0,
        },
    )
    session.add(ev)
    session.flush()
    return current_rollout_mode(session, principal.space_id, op_slug=clean_op)


def _skill_package_versions() -> dict[str, Any]:
    _, core_ver, _, _ = skill_engine.read_core_skill()
    _, probe_ver = skill_engine.read_probe_markdown()
    _, kit_ver = skill_engine.read_contest_kit_markdown()
    return {
        "probe": {
            "name": skill_engine.PROBE_NAME,
            "version": probe_ver,
            "manifest_path": "/api/v1/skills/probe/manifest",
        },
        "thin": {
            "name": "ascend-apex-thin",
            "version": core_ver,
            "markdown_path": "/api/v1/skills/core.md",
        },
        "contest_kit": {
            "name": skill_engine.CONTEST_KIT_NAME,
            "version": kit_ver,
            "manifest_path": "/api/v1/skills/contest-kit/manifest",
        },
    }


def _material_policy_summary(
    principal: Principal, *, include_counts: bool
) -> dict[str, Any]:
    rules = None
    policy_error = None
    try:
        rules = material_policy.policy(principal.space_id)
    except ApiError as exc:
        policy_error = exc.code

    if rules is None:
        return {
            "configured": False,
            "error": policy_error,
            "caller_role": "unconfigured",
            "external_enabled": False,
            "external_budget": 0,
            "summary_available": False,
        }

    caller_role = "unbound"
    caller_expires_at = None
    ids = {principal.agent_id}
    if principal.user_id:
        ids.add(principal.user_id)
    matches = [rules.subjects[k] for k in ids if k in rules.subjects]
    if len(matches) == 1:
        caller_role = matches[0].role
        caller_expires_at = matches[0].expires_at.isoformat()

    out: dict[str, Any] = {
        "configured": True,
        "revision": str(rules.revision),
        "caller_role": caller_role,
        "caller_expires_at": caller_expires_at,
        "judge_channels": {
            k: material_policy.enabled(rules, k) for k in ("probe", "main")
        },
        "external_enabled": False,
        "external_budget": 0,
        "summary_available": bool(
            rules.summary and rules.summary.expires_at > datetime.now(UTC)
        ),
    }
    if include_counts:
        now = datetime.now(UTC)
        by_role = Counter(b.role for b in rules.subjects.values() if b.expires_at > now)
        expired = sum(1 for b in rules.subjects.values() if b.expires_at <= now)
        out["active_subjects_by_role"] = dict(by_role)
        out["expired_subjects"] = expired
    return out


def _probe_isolation_summary(session: Session, space_id: UUID) -> list[dict[str, Any]]:
    from app.platform import probe_isolation
    from app.platform.models import OpConfig

    cfgs = list(
        session.scalars(
            select(OpConfig)
            .where(OpConfig.space_id == space_id)
            .order_by(OpConfig.op_slug.asc())
        ).all()
    )
    items: list[dict[str, Any]] = []
    for cfg in cfgs:
        iso = probe_isolation.get_probe_isolation_cfg(cfg, session=session)
        items.append(
            {
                "op_slug": cfg.op_slug,
                "mode": iso.mode,
                "probe_shell_rev": iso.probe_shell_rev,
                "block_candidate_to_probe": iso.block_candidate_to_probe,
                "max_probe_added_lines": iso.max_probe_added_lines,
            }
        )
    return items


def governance_status(session: Session, principal: Principal) -> dict[str, Any]:
    """Authorized read view for Settings page. Never leaks secrets or unauthorized details."""
    is_maintainer = "maintainer:write" in principal.scopes
    rollout = current_rollout_mode(session, principal.space_id)
    return {
        "space_id": str(principal.space_id),
        "protocol_mode": {
            "space_mode": rollout["space_mode"],
            "op_modes": rollout["op_modes"],
            "preserves_h10_isolation": True,
            "external_budget": 0,
            "recent_changes": rollout["history"][:5] if is_maintainer else [],
        },
        "skill_packages": _skill_package_versions(),
        "material_policy": _material_policy_summary(
            principal, include_counts=is_maintainer
        ),
        "probe_isolation": _probe_isolation_summary(session, principal.space_id),
        "permissions": {
            "is_maintainer": is_maintainer,
            "can_edit_mode": is_maintainer,
            "can_run_migration": is_maintainer,
            "can_view_policy_detail": is_maintainer,
        },
    }


def governance_detail(session: Session, principal: Principal) -> dict[str, Any]:
    """Maintainer-only governance detail: policy counts, limits, template diffs, migration summary."""
    _require_maintainer(principal)
    from app.platform import commander, probe_gate, probe_migration

    period = probe_plans.utcnow().date().isoformat()
    rollout = current_rollout_mode(session, principal.space_id)
    tpl_review = probe_guidance.review_defaults(
        session,
        principal.space_id,
        commander.BUILTIN_PROMPT_TEMPLATES,
        actor_name=principal.display_name or "maintainer",
        dry_run=True,
    )
    inv = probe_migration.inventory(session, principal)
    observe_rows = session.scalars(
        select(ProbeEvent)
        .where(
            ProbeEvent.space_id == principal.space_id,
            ProbeEvent.task_id == probe_migration.MIGRATION_TASK_ID,
            ProbeEvent.kind == "observe_diff",
        )
        .order_by(ProbeEvent.created_at.desc())
        .limit(15)
    ).all()
    gate_audits = probe_gate.list_gate_audits(session, principal, limit=20)
    return {
        "space_id": str(principal.space_id),
        "protocol_mode": rollout,
        "skill_packages": _skill_package_versions(),
        "material_policy": _material_policy_summary(principal, include_counts=True),
        "probe_isolation": _probe_isolation_summary(session, principal.space_id),
        "gate_audits": gate_audits["items"],
        "budget_limits": _active_budget_limits(session, principal.space_id, period),
        "template_review": tpl_review,
        "migration_inventory": inv,
        "observe_diffs": [
            {
                "id": str(r.id),
                "at": r.created_at.isoformat() if r.created_at else None,
                **(r.payload if isinstance(r.payload, dict) else {}),
            }
            for r in observe_rows
        ],
    }
