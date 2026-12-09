from datetime import datetime, timedelta
from hashlib import sha256
from json import dumps
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
    and_,
    func,
    or_,
    select,
)
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.auth import Principal
from app.errors import ApiError
from app.governance.rules import Action, Decision
from app.governance.scope import Overlap, matches_verification_profile, scope_overlap
from app.intake import audit
from app.models import (
    AuditEvent,
    Base,
    Evidence,
    Proposal,
    created_timestamp,
    uuid_primary_key,
)


class VerificationTask(Base):
    __tablename__ = "verification_tasks"
    __table_args__ = (
        ForeignKeyConstraint(
            ["space_id", "team_id", "proposal_id"],
            ["proposals.space_id", "proposals.team_id", "proposals.id"],
        ),
        ForeignKeyConstraint(
            ["space_id", "team_id", "claimed_by"],
            [
                "agent_credentials.space_id",
                "agent_credentials.team_id",
                "agent_credentials.id",
            ],
        ),
        UniqueConstraint("space_id", "team_id", "id"),
        UniqueConstraint("space_id", "team_id", "proposal_id", "decision_hash"),
        CheckConstraint(
            "status IN ('pending','running','completed','canceled','dead')",
            name="ck_verification_tasks_status",
        ),
        CheckConstraint(
            "attempts >= 0 AND max_attempts > 0 AND budget_seconds > 0",
            name="ck_verification_tasks_budget",
        ),
        CheckConstraint(
            "(status = 'running') = (lease_token IS NOT NULL AND lease_until IS NOT NULL AND claimed_by IS NOT NULL AND claimed_profile IS NOT NULL)",
            name="ck_verification_tasks_lease",
        ),
        Index(
            "ix_verification_tasks_ready",
            "space_id",
            "team_id",
            "status",
            "priority",
            "created_at",
        ),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID]
    team_id: Mapped[UUID]
    proposal_id: Mapped[UUID]
    decision_hash: Mapped[str] = mapped_column(String(64))
    spec: Mapped[dict] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(16), server_default="pending")
    priority: Mapped[int] = mapped_column(server_default="0")
    attempts: Mapped[int] = mapped_column(server_default="0")
    max_attempts: Mapped[int] = mapped_column(server_default="3")
    budget_seconds: Mapped[int] = mapped_column(server_default="600")
    claimed_by: Mapped[UUID | None]
    claimed_profile: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    lease_token: Mapped[UUID | None]
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = created_timestamp()


class VerificationResult(Base):
    __tablename__ = "verification_results"
    __table_args__ = (
        ForeignKeyConstraint(
            ["space_id", "team_id", "task_id"],
            [
                "verification_tasks.space_id",
                "verification_tasks.team_id",
                "verification_tasks.id",
            ],
        ),
        ForeignKeyConstraint(
            ["space_id", "team_id", "actor_id"],
            [
                "agent_credentials.space_id",
                "agent_credentials.team_id",
                "agent_credentials.id",
            ],
        ),
        UniqueConstraint("space_id", "team_id", "id"),
        CheckConstraint(
            "outcome IN ('passed','failed','insufficient_signal')",
            name="ck_verification_results_outcome",
        ),
    )

    id: Mapped[UUID] = uuid_primary_key()
    task_id: Mapped[UUID] = mapped_column(unique=True)
    space_id: Mapped[UUID]
    team_id: Mapped[UUID]
    actor_id: Mapped[UUID]
    lease_digest: Mapped[str] = mapped_column(String(64))
    result_hash: Mapped[str] = mapped_column(String(64))
    outcome: Mapped[str] = mapped_column(String(24))
    summary: Mapped[str] = mapped_column(String(1000))
    execution_profile: Mapped[dict] = mapped_column(JSONB)
    created_at: Mapped[datetime] = created_timestamp()


class VerificationResultEvidence(Base):
    __tablename__ = "verification_result_evidence"
    __table_args__ = (
        ForeignKeyConstraint(
            ["space_id", "team_id", "result_id"],
            [
                "verification_results.space_id",
                "verification_results.team_id",
                "verification_results.id",
            ],
        ),
        ForeignKeyConstraint(
            ["space_id", "team_id", "evidence_id"],
            ["evidence.space_id", "evidence.team_id", "evidence.id"],
        ),
    )

    result_id: Mapped[UUID] = mapped_column(primary_key=True)
    evidence_id: Mapped[UUID] = mapped_column(primary_key=True)
    space_id: Mapped[UUID]
    team_id: Mapped[UUID]


def _digest(payload: dict) -> str:
    return sha256(
        dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    ).hexdigest()


def record_verification_task(
    session: Session, proposal: Proposal, decision: Decision
) -> UUID | None:
    """Record a stable in-space task alongside its assessment and audit event."""
    if (
        decision.action not in {Action.REQUEST_VERIFICATION, Action.MARK_DISPUTED}
        or not decision.verification_spec
    ):
        return None
    spec = {
        **decision.verification_spec,
        "targets": sorted(
            decision.targets, key=lambda target: (target["id"], target["revision"])
        ),
    }
    identity = {
        "space_id": proposal.space_id,
        "team_id": proposal.team_id,
        "proposal_id": proposal.id,
        "decision_hash": _digest(spec),
    }
    task_id = session.scalar(
        insert(VerificationTask)
        .values(
            **identity, spec=spec, priority=int(decision.action == Action.MARK_DISPUTED)
        )
        .on_conflict_do_nothing(index_elements=list(identity))
        .returning(VerificationTask.id)
    )
    if task_id is None:
        return session.scalar(select(VerificationTask.id).filter_by(**identity))
    session.add(
        AuditEvent(
            space_id=proposal.space_id,
            team_id=proposal.team_id,
            action="verification.recorded",
            entity_id=task_id,
            details={
                "proposal_id": str(proposal.id),
                "reason": decision.reason_codes[0],
            },
        )
    )
    return task_id


def _owned_tasks(principal: Principal):
    return select(VerificationTask).filter_by(
        space_id=principal.space_id, team_id=principal.team_id
    )


def _lock_task(
    session: Session, principal: Principal, task_id: UUID
) -> VerificationTask:
    task = session.scalar(
        _owned_tasks(principal)
        .where(VerificationTask.id == task_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if task is None:
        raise ApiError(
            404, "VERIFICATION_TASK_NOT_FOUND", "Verification task unavailable"
        )
    return task


def _clock(session: Session) -> datetime:
    return session.execute(select(func.clock_timestamp())).scalar_one()


def list_tasks(
    session: Session, principal: Principal, profile: dict, *, limit: int = 20
) -> list[VerificationTask]:
    statement = (
        _owned_tasks(principal)
        .where(
            VerificationTask.attempts < VerificationTask.max_attempts,
            or_(
                VerificationTask.status == "pending",
                and_(
                    VerificationTask.status == "running",
                    VerificationTask.lease_until <= func.clock_timestamp(),
                ),
            ),
        )
        .order_by(
            VerificationTask.priority.desc(),
            VerificationTask.created_at,
            VerificationTask.id,
        )
    )
    matches = []
    for task in session.scalars(statement.execution_options(yield_per=64)):
        if matches_verification_profile(task.spec["scope"], profile):
            matches.append(task)
            if len(matches) == limit:
                break
    return matches


def claim_task(
    session: Session,
    principal: Principal,
    task_id: UUID,
    profile: dict,
    *,
    available_seconds: int,
    request_id: UUID,
) -> VerificationTask:
    task = _lock_task(session, principal, task_id)
    if available_seconds < task.budget_seconds or not matches_verification_profile(
        task.spec["scope"], profile
    ):
        raise ApiError(
            422,
            "VERIFICATION_PROFILE_MISMATCH",
            "The execution profile or available budget does not meet the task requirements",
        )
    now = _clock(session)
    if task.status == "running" and task.lease_until > now:
        if task.claimed_by == principal.agent_id and task.claimed_profile == profile:
            return task
        raise ApiError(
            409,
            "VERIFICATION_ALREADY_LEASED",
            "The verification task has an active lease",
        )
    if task.status not in {"pending", "running"} or task.attempts >= task.max_attempts:
        raise ApiError(
            409,
            "VERIFICATION_NOT_RUNNABLE",
            "The verification task is no longer runnable",
        )
    task.status, task.claimed_by, task.claimed_profile = (
        "running",
        principal.agent_id,
        profile,
    )
    task.lease_token, task.lease_until = (
        uuid4(),
        now + timedelta(seconds=task.budget_seconds),
    )
    task.attempts += 1
    audit(
        session,
        principal,
        task.id,
        "verification.claimed",
        request_id,
        {"attempt": task.attempts},
    )
    return task


def _clear_lease(task: VerificationTask) -> None:
    task.lease_token = task.lease_until = task.claimed_by = task.claimed_profile = None


def reap_expired_verification_tasks(session: Session, *, limit: int = 32) -> int:
    """Move exhausted verification leases to the audit-visible terminal state."""
    statement = (
        select(VerificationTask)
        .where(
            VerificationTask.status == "running",
            VerificationTask.lease_until <= func.clock_timestamp(),
            VerificationTask.attempts >= VerificationTask.max_attempts,
        )
        .order_by(VerificationTask.lease_until, VerificationTask.id)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    expired = session.scalars(statement.execution_options(populate_existing=True)).all()
    for task in expired:
        task.status = "dead"
        _clear_lease(task)
        session.add(
            AuditEvent(
                space_id=task.space_id,
                team_id=task.team_id,
                action="verification.dead",
                entity_id=task.id,
                details={"attempts": task.attempts, "reason": "ATTEMPTS_EXHAUSTED"},
            )
        )
    return len(expired)


def submit_result(
    session: Session,
    principal: Principal,
    task_id: UUID,
    lease_token: UUID,
    *,
    outcome: str,
    summary: str,
    evidence_ids: list[UUID],
    request_id: UUID,
) -> tuple[VerificationResult, bool]:
    task = _lock_task(session, principal, task_id)
    lease_digest = sha256(lease_token.bytes).hexdigest()
    result_hash = _digest(
        {
            "outcome": outcome,
            "summary": summary,
            "evidence_ids": sorted({str(evidence_id) for evidence_id in evidence_ids}),
        }
    )
    if task.status == "completed":
        existing = session.scalar(
            select(VerificationResult).filter_by(
                task_id=task_id, space_id=principal.space_id, team_id=principal.team_id
            )
        )
        if existing is not None and (
            existing.actor_id,
            existing.lease_digest,
            existing.result_hash,
        ) == (principal.agent_id, lease_digest, result_hash):
            return existing, True
        raise ApiError(
            409,
            "VERIFICATION_ALREADY_COMPLETED",
            "A different verification result is already recorded",
        )
    if (
        task.status != "running"
        or task.lease_token != lease_token
        or task.claimed_by != principal.agent_id
        or task.lease_until <= _clock(session)
    ):
        raise ApiError(
            409, "VERIFICATION_LEASE_LOST", "The verification lease is no longer valid"
        )
    owned_evidence = session.scalars(
        select(Evidence)
        .filter_by(space_id=principal.space_id, team_id=principal.team_id)
        .where(Evidence.id.in_(set(evidence_ids)))
    ).all()
    if not owned_evidence or {item.id for item in owned_evidence} != set(evidence_ids):
        raise ApiError(
            422, "EVIDENCE_REQUIRED", "One or more evidence references are unavailable"
        )
    profile = task.claimed_profile
    if any(
        item.payload.get("source_type") != "direct_measurement"
        or scope_overlap(profile, {key: item.payload.get(key) for key in profile})
        != Overlap.OVERLAP
        for item in owned_evidence
    ):
        raise ApiError(
            422,
            "VERIFICATION_EVIDENCE_MISMATCH",
            "Verification evidence must directly measure the leased execution profile",
        )
    if task.lease_until <= _clock(session):
        raise ApiError(
            409, "VERIFICATION_LEASE_LOST", "The verification lease is no longer valid"
        )
    result = VerificationResult(
        id=uuid4(),
        task_id=task.id,
        space_id=task.space_id,
        team_id=task.team_id,
        actor_id=principal.agent_id,
        lease_digest=lease_digest,
        result_hash=result_hash,
        outcome=outcome,
        summary=summary,
        execution_profile=profile,
    )
    session.add(result)
    session.flush()
    session.add_all(
        VerificationResultEvidence(
            result_id=result.id,
            evidence_id=item.id,
            space_id=task.space_id,
            team_id=task.team_id,
        )
        for item in owned_evidence
    )
    task.status = "completed"
    _clear_lease(task)
    audit(
        session,
        principal,
        task.id,
        "verification.completed",
        request_id,
        {"result_id": str(result.id), "outcome": outcome},
    )
    return result, False


def cancel_task(
    session: Session,
    principal: Principal,
    task_id: UUID,
    *,
    request_id: UUID,
    reason: str,
) -> None:
    """Trusted maintenance path. The caller authorizes the maintainer role."""
    task = _lock_task(session, principal, task_id)
    if task.status == "canceled":
        return
    if task.status == "completed":
        raise ApiError(
            409,
            "VERIFICATION_ALREADY_COMPLETED",
            "The verification task has a recorded result",
        )
    task.status = "canceled"
    _clear_lease(task)
    audit(
        session,
        principal,
        task.id,
        "verification.canceled",
        request_id,
        {"reason": reason},
    )
