from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.models import AuditEvent, Job

CLAIMED = "governance.job.claimed"


@dataclass(frozen=True)
class Lease:
    job_id: UUID
    space_id: UUID
    team_id: UUID
    proposal_id: UUID
    lease_token: UUID
    lease_until: datetime
    attempts: int


def _clock(session: Session) -> datetime:
    return session.execute(select(func.clock_timestamp())).scalar_one()


def _audit(
    session: Session, job: Job, action: str, details: dict, now: datetime
) -> None:
    session.add(
        AuditEvent(
            space_id=job.space_id,
            team_id=job.team_id,
            action=action,
            entity_id=job.id,
            created_at=now,
            details={
                "proposal_id": str(job.proposal_id),
                "attempts": job.attempts,
                **details,
            },
        )
    )


def _retire(session: Session, job: Job, reason: str, now: datetime) -> None:
    job.status = "dead"
    job.lease_token = job.lease_until = None
    job.last_error = reason
    _audit(session, job, "governance.job.dead", {"reason": reason}, now)


def _reap_exhausted(session: Session, now: datetime) -> None:
    expired_and_exhausted = (
        select(Job)
        .where(
            Job.attempts >= Job.max_attempts,
            or_(
                Job.status == "pending",
                and_(Job.status == "running", Job.lease_until <= now),
            ),
        )
        .order_by(Job.created_at, Job.id)
        .limit(32)
        .with_for_update(skip_locked=True)
    )
    for job in session.scalars(
        expired_and_exhausted.execution_options(populate_existing=True)
    ):
        _retire(session, job, "ATTEMPTS_EXHAUSTED", now)


def _lease_duration(seconds: int) -> timedelta:
    if type(seconds) is not int or not 1 <= seconds <= 3600:
        raise ValueError("lease_seconds must be an integer from 1 to 3600")
    return timedelta(seconds=seconds)


def claim_job(session: Session, *, lease_seconds: int = 120) -> Lease | None:
    """Claim work in a short transaction and rotate toward less recently served teams."""
    duration = _lease_duration(lease_seconds)
    now = _clock(session)
    _reap_exhausted(session, now)
    last_claim = (
        select(func.max(AuditEvent.created_at))
        .where(
            AuditEvent.space_id == Job.space_id,
            AuditEvent.team_id == Job.team_id,
            AuditEvent.action == CLAIMED,
        )
        .correlate(Job)
        .scalar_subquery()
    )
    available = (
        select(Job)
        .where(
            Job.attempts < Job.max_attempts,
            or_(
                and_(Job.status == "pending", Job.available_at <= now),
                and_(Job.status == "running", Job.lease_until <= now),
            ),
        )
        .order_by(
            last_claim.asc().nulls_first(),
            Job.priority.desc(),
            Job.available_at,
            Job.created_at,
            Job.id,
        )
    )
    job = session.scalars(
        available.limit(1)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    ).first()
    if job is None:
        return None
    claimed_at = _clock(session)
    recovered = job.status == "running"
    token, deadline = uuid4(), claimed_at + duration
    job.status = "running"
    job.attempts += 1
    job.lease_token, job.lease_until = token, deadline
    _audit(session, job, CLAIMED, {"recovered_expired_lease": recovered}, claimed_at)
    return Lease(
        job.id,
        job.space_id,
        job.team_id,
        job.proposal_id,
        token,
        deadline,
        job.attempts,
    )


def lock_lease(session: Session, job_id: UUID, lease_token: UUID) -> Job | None:
    """Lock a live lease for an atomic fenced mutation in the current transaction."""
    statement = (
        select(Job)
        .where(
            Job.id == job_id,
            Job.status == "running",
            Job.lease_token == lease_token,
            Job.lease_until > func.clock_timestamp(),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    job = session.scalars(statement).one_or_none()
    if job is None or job.lease_until <= _clock(session):
        return None
    return job


def renew_lease(
    session: Session, job_id: UUID, lease_token: UUID, *, lease_seconds: int = 120
) -> datetime | None:
    duration = _lease_duration(lease_seconds)
    job = lock_lease(session, job_id, lease_token)
    if job is None:
        return None
    job.lease_until = max(job.lease_until, _clock(session) + duration)
    return job.lease_until


def complete_job(
    session: Session, job_id: UUID, lease_token: UUID, *, details: dict | None = None
) -> bool:
    job = lock_lease(session, job_id, lease_token)
    if job is None:
        return False
    job.status = "completed"
    job.lease_token = job.lease_until = None
    job.last_error = None
    _audit(session, job, "governance.job.completed", details or {}, _clock(session))
    return True


def retry_job(
    session: Session,
    job_id: UUID,
    lease_token: UUID,
    *,
    reason: str,
    delay_seconds: int | None = None,
) -> bool:
    if delay_seconds is not None and (
        type(delay_seconds) is not int or not 0 <= delay_seconds <= 86400
    ):
        raise ValueError("delay_seconds must be an integer from 0 to 86400")
    if not reason or len(reason) > 200:
        raise ValueError("reason must be a nonempty code of at most 200 characters")
    job = lock_lease(session, job_id, lease_token)
    if job is None:
        return False
    now = _clock(session)
    if job.attempts >= job.max_attempts:
        _retire(session, job, reason, now)
        return True
    if delay_seconds is None:
        delay_seconds = min(2 ** min(job.attempts, 9), 300) + (lease_token.int % 5)
    job.status = "pending"
    job.lease_token = job.lease_until = None
    job.last_error = reason
    job.available_at = now + timedelta(seconds=delay_seconds)
    _audit(
        session,
        job,
        "governance.job.retry",
        {"reason": reason, "delay_seconds": delay_seconds},
        now,
    )
    return True
