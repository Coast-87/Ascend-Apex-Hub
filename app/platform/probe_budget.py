"""Shared UTC limits and legacy Judge accounting. Never contacts a submitter."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import and_, func, or_, select

from app.platform.models import JudgeSubmission, OpConfig, ProbeAttempt, ProbeEvent
from app.platform.probe_plans import OPEN, check, digest, lock_judge_budget, lock_space

PENDING = "PENDING_RECONCILIATION"


def _send_event():
    # UNIQUE(space_id, kind, event_key) keeps this a one-to-zero-or-one join.
    return and_(
        ProbeAttempt.origin == "judge",
        ProbeEvent.space_id == ProbeAttempt.space_id,
        ProbeEvent.kind == "judge_send",
        ProbeEvent.event_key == ProbeAttempt.execution_key,
    )


def _charged_period():
    # Reservations are immutable. Older events and non-Judge attempts have
    # no send period and retain their original accounting date.
    return func.coalesce(ProbeEvent.payload["period"].astext, ProbeAttempt.period)


def _active_on(period):
    return or_(ProbeAttempt.state.in_(OPEN), _charged_period() == period)


def attempts_on(space, period):
    """The overview and enforcement use the same UTC day and pending reservations."""
    return (
        select(ProbeAttempt)
        .outerjoin(ProbeEvent, _send_event())
        .where(ProbeAttempt.space_id == space, _active_on(period))
    )


def remaining(db, space, now, account, op, limits, *, task_id=None, revision=None):
    """Each active/charged attempt contributes once per applicable dimension."""
    period = now.date().isoformat()
    day = _active_on(period)
    filters = {
        "space": day,
        "account": day & (ProbeAttempt.account_ref == account),
        "operator": day & (ProbeAttempt.op_slug == op),
    }
    if task_id:
        filters.update(
            task=ProbeAttempt.task_id == task_id,
            plan=(ProbeAttempt.task_id == task_id)
            & (ProbeAttempt.revision == revision),
        )
    counts = db.execute(
        select(*(func.count().filter(filters[name]) for name in limits))
        .select_from(ProbeAttempt)
        .outerjoin(ProbeEvent, _send_event())
        .where(
            ProbeAttempt.space_id == space,
            ProbeAttempt.state != "released",
            or_(day, ProbeAttempt.task_id == task_id),
        )
    ).one()
    return {name: limit - count for (name, limit), count in zip(limits.items(), counts)}


def transition(db, a, reason, actor=None, *, probe_binding=None):
    db.add(
        ProbeEvent(
            space_id=a.space_id,
            task_id=a.task_id,
            revision=a.revision,
            kind="judge_transition" if a.origin == "judge" else "transition",
            actor_id=actor or a.actor_id,
            event_key=a.execution_key
            if reason == "judge_dispatch"
            else digest(a.id, uuid4()),
            payload={
                "attempt_id": str(a.id),
                **({"probe_binding": probe_binding} if probe_binding else {}),
                "state": a.state,
                "reason": reason,
                "period": a.period,
                "lease_until": a.lease_until.isoformat(),
            },
        )
    )
    db.flush()


def expire_attempts(db, space, now):
    # Callers hold the space advisory lock.
    for a in db.scalars(
        select(ProbeAttempt).where(
            ProbeAttempt.space_id == space,
            ProbeAttempt.state.in_(("reserved", "claimed")),
            ProbeAttempt.lease_until <= now,
        )
    ):
        a.state = "released" if a.state == "reserved" else "uncertain"
        transition(db, a, "lease_expired")


def daily_used_on(submitter, now):
    """The node counter is stamped by its last heartbeat; open ledger rows never expire here."""
    stamp = submitter.last_heartbeat
    if stamp and stamp.astimezone(UTC).date() < now.astimezone(UTC).date():
        return 0
    return int(submitter.daily_used or 0)


def _dispatch_remaining(db, sub, submitter, now, *, protect_reserve):
    """Shared account, space and operator headroom, including all pending attempts."""
    period = now.date().isoformat()
    account = str(submitter.id)
    account_limit = submitter.daily_limit
    if protect_reserve and sub.action == "promote_main":
        # A restarted Edge can report zero daily_used. Respect the durable ledger
        # as well, leaving the configured quota available for an approved rollback.
        reserve = db.scalar(
            select(OpConfig.daily_reserve_count).where(
                OpConfig.space_id == sub.space_id, OpConfig.op_slug == sub.op_slug
            )
        )
        if reserve is None:
            return {"account": -1}, -1
        account_limit -= max(0, reserve)
    limits = {"account": account_limit}
    for level, key in (
        ("space", "all"),
        ("account", account),
        ("operator", sub.op_slug),
    ):
        cap = db.scalar(
            select(ProbeEvent).where(
                ProbeEvent.space_id == sub.space_id,
                ProbeEvent.kind == "limit",
                ProbeEvent.event_key == digest(period, level, key),
            )
        )
        if cap:
            limits[level] = min(
                cap.payload["limit"], limits.get(level, cap.payload["limit"])
            )
    left = remaining(db, sub.space_id, now, account, sub.op_slug, limits)
    return left, account_limit


def reservation_fits(db, sub, submitter, now):
    # The caller has verified this exact outstanding attempt. Zero remaining
    # after counting it is valid; only a deficit requires withholding consent.
    left, account_limit = _dispatch_remaining(
        db, sub, submitter, now, protect_reserve=True
    )
    # The ledger includes this reservation, but the node reports only actual usage.
    return (
        submitter.status in ("online", "cooldown")
        and daily_used_on(submitter, now) + 1 <= account_limit
        and all(balance >= 0 for balance in left.values())
    )


def reserve_dispatch(
    db, sub, submitter, now, *, execution_key=None, actor=None, probe_binding=None
) -> str:
    """All existing Judge paths go through this final dequeue, including retries."""
    if daily_used_on(submitter, now) >= submitter.daily_limit:
        return "blocked"
    lock_judge_budget(db, sub.space_id, lock_space)
    # Two different main nodes can lock different queue rows before either reserves.
    # Recheck under the same space lock held through the dispatch commit.
    if sub.target_kind == "main" and db.scalar(
        select(JudgeSubmission.id)
        .where(
            JudgeSubmission.space_id == sub.space_id,
            JudgeSubmission.target_kind == "main",
            JudgeSubmission.queue_status == "dispatched",
            JudgeSubmission.id != sub.id,
        )
        .limit(1)
    ):
        return "blocked"
    expire_attempts(db, sub.space_id, now)
    period = now.date().isoformat()
    account = str(submitter.id)
    left, account_limit = _dispatch_remaining(
        db, sub, submitter, now, protect_reserve=bool(execution_key)
    )
    if left.get("space", 1) <= 0:
        return "blocked"
    if left["account"] <= 0:
        return "skip_row" if account_limit < submitter.daily_limit else "blocked"
    if left.get("operator", 1) <= 0:
        return "skip_operator"
    if db.get(ProbeAttempt, sub.id):
        return "skip_row"
    a = ProbeAttempt(
        id=sub.id,
        origin="judge",
        space_id=sub.space_id,
        task_id=sub.run_id or sub.id,
        revision=1,
        execution_key=execution_key or digest("judge", sub.space_id, sub.id),
        actor_id=submitter.id,
        request_id=str(sub.id),
        account_ref=account,
        op_slug=sub.op_slug,
        period=period,
        state="uncertain",
        lease_until=now,
    )
    # Once a dispatch response is committed we cannot prove whether it was sent.
    db.add(a)
    transition(db, a, "judge_dispatch", actor=actor, probe_binding=probe_binding)
    return "reserved"


def settle_dispatch(db, sub, now, *, released=False):
    row = db.scalar(
        select(ProbeAttempt)
        .where(
            ProbeAttempt.space_id == sub.space_id,
            ProbeAttempt.id == sub.id,
            ProbeAttempt.origin == "judge",
            ProbeAttempt.request_id == str(sub.id),
        )
        .with_for_update()
    )
    if row is None:
        return  # Pre-migration dispatch. No synthetic receipt.
    check(row.state == "uncertain", "JUDGE_ALREADY_SETTLED")
    if not released:
        receipt = digest("judge", sub.submission_id or str(sub.id))
        check(
            not db.scalar(
                select(ProbeAttempt.id).where(
                    ProbeAttempt.space_id == sub.space_id,
                    ProbeAttempt.receipt_key == receipt,
                )
            ),
            "RECEIPT_ALREADY_BOUND",
        )
        row.receipt_key = receipt
    row.state = "released" if released else "consumed"
    transition(db, row, "judge_" + row.state)
    if not released:
        return db.scalar(
            select(_charged_period())
            .select_from(ProbeAttempt)
            .outerjoin(ProbeEvent, _send_event())
            .where(ProbeAttempt.space_id == sub.space_id, ProbeAttempt.id == sub.id)
        )
    return None


def release_unsent(db, principal, submission_id: UUID, proof: str):
    check("maintainer:write" in principal.scopes, "MAINTAINER_REQUIRED", 403)
    row = db.scalar(
        select(JudgeSubmission)
        .where(
            JudgeSubmission.space_id == principal.space_id,
            JudgeSubmission.id == submission_id,
        )
        .with_for_update()
    )
    check(row, "SUBMISSION_NOT_FOUND", 404)
    check(
        row.queue_status == "dispatched"
        and row.status == PENDING
        and not row.submission_id,
        "NOT_RECONCILABLE",
    )
    now = datetime.now(UTC)
    settle_dispatch(db, row, now, released=True)
    row.queue_status = "canceled"
    row.status = "CONFIRMED_UNSENT"
    row.reported_at = now
    db.add(
        ProbeEvent(
            space_id=row.space_id,
            task_id=row.run_id or row.id,
            actor_id=principal.agent_id,
            revision=1,
            kind="unsent",
            event_key=digest(row.id),
            payload={"submission_row_id": str(row.id), "proof": proof},
        )
    )
    db.flush()
    return {"submission_row_id": str(row.id), "queue_status": row.queue_status}
