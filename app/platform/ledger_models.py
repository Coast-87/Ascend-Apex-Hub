"""V3 ledger. All rows, including audit rows, belong to exactly one private team."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models import Base, created_timestamp, uuid_primary_key


class TeamRow:
    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID]
    team_id: Mapped[UUID]


class Batched:
    batch_id: Mapped[str] = mapped_column(String(32), server_default="b1")


class Versioned(Batched):
    problem_version_id: Mapped[int] = mapped_column(server_default="1")


class Evaluated(Versioned):
    evaluation_round_id: Mapped[int] = mapped_column(server_default="1")


def team_fk():
    return ForeignKeyConstraint(
        ["space_id", "team_id"], ["memberships.space_id", "memberships.team_id"]
    )


class LedgerPolicy(TeamRow, Base):
    """Serialize quota reservations across all operators, even on the first request."""

    __tablename__ = "v3_ledger_policies"
    __table_args__ = (
        team_fk(),
        UniqueConstraint("space_id", "team_id"),
        CheckConstraint("lock_minutes BETWEEN 30 AND 180"),
        CheckConstraint(
            "daily_probe >= 0 AND daily_main >= recovery_reserve AND recovery_reserve >= 0"
        ),
    )
    lock_minutes: Mapped[int] = mapped_column(server_default="30")
    daily_main: Mapped[int] = mapped_column(server_default="100")
    daily_probe: Mapped[int] = mapped_column(server_default="100")
    recovery_reserve: Mapped[int] = mapped_column(server_default="3")
    cutoff_locked: Mapped[bool] = mapped_column(server_default=text("false"))


class Submission(Evaluated, TeamRow, Base):
    """Immutable request materials and a single platform receipt per reservation."""

    __tablename__ = "v3_submissions"
    __table_args__ = (
        team_fk(),
        UniqueConstraint("space_id", "team_id", "request_id"),
        UniqueConstraint("space_id", "team_id", "submission_id"),
        UniqueConstraint(
            "space_id",
            "team_id",
            "batch_id",
            "problem_version_id",
            "op_slug",
            "track",
            "rev",
        ),
        UniqueConstraint(
            "space_id", "team_id", "batch_id", "problem_version_id", "op_slug", "id"
        ),
        CheckConstraint("track IN ('main','probe')"),
        CheckConstraint("kind IN ('first','retest','retry','restore')"),
        CheckConstraint("status IN ('pending','final')"),
        CheckConstraint("track='main' OR kind <> 'restore'"),
        Index("ix_v3_submissions_recent", "space_id", "team_id", "created_at"),
    )
    request_id: Mapped[UUID]
    submission_id: Mapped[str | None] = mapped_column(String(160))
    op_slug: Mapped[str] = mapped_column(String(80))
    track: Mapped[str] = mapped_column(String(8))
    kind: Mapped[str] = mapped_column(String(8))
    actor_id: Mapped[UUID]
    author_id: Mapped[UUID | None]
    actor: Mapped[str] = mapped_column(String(128))
    rev: Mapped[int]
    parent_rev: Mapped[int | None]
    golden_sha256: Mapped[str | None] = mapped_column(String(64))
    git_parent: Mapped[str] = mapped_column(String(128))
    sha256: Mapped[str] = mapped_column(String(64))
    files: Mapped[dict] = mapped_column(JSONB, deferred=True)
    tests: Mapped[dict] = mapped_column(JSONB, deferred=True)
    receipt: Mapped[dict | None] = mapped_column(JSONB, deferred=True)
    status: Mapped[str] = mapped_column(String(8), server_default="pending")
    result: Mapped[str | None] = mapped_column(String(64))
    score: Mapped[float | None]
    created_at: Mapped[datetime] = created_timestamp()
    finalized_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


def pointer(column: str):
    scope = ["space_id", "team_id", "batch_id", "problem_version_id", "op_slug"]
    return ForeignKeyConstraint(
        [*scope, column], [f"v3_submissions.{x}" for x in [*scope, "id"]]
    )


class Operator(Versioned, TeamRow, Base):
    __tablename__ = "v3_operators"
    __table_args__ = (
        team_fk(),
        UniqueConstraint(
            "space_id", "team_id", "batch_id", "problem_version_id", "op_slug"
        ),
        pointer("latest_id"),
        pointer("golden_id"),
        pointer("previous_golden_id"),
        pointer("pending_id"),
    )
    op_slug: Mapped[str] = mapped_column(String(80))
    latest_id: Mapped[UUID | None]
    golden_id: Mapped[UUID | None]
    previous_golden_id: Mapped[UUID | None]
    pending_id: Mapped[UUID | None]
    lock_id: Mapped[UUID | None]
    holder_id: Mapped[UUID | None]
    holder_name: Mapped[str | None] = mapped_column(String(128))
    web_owner: Mapped[UUID | None]
    delegated_agent: Mapped[UUID | None]
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SourceGrant(Versioned, TeamRow, Base):
    __tablename__ = "v3_source_grants"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "space_id", "team_id"],
            [
                "user_memberships.user_id",
                "user_memberships.space_id",
                "user_memberships.team_id",
            ],
            ondelete="CASCADE",
        ),
        UniqueConstraint(
            "space_id",
            "team_id",
            "batch_id",
            "problem_version_id",
            "op_slug",
            "user_id",
        ),
    )
    op_slug: Mapped[str] = mapped_column(String(80))
    user_id: Mapped[UUID]


class LedgerAudit(Evaluated, TeamRow, Base):
    __tablename__ = "v3_ledger_audits"
    __table_args__ = (
        team_fk(),
        Index("ix_v3_audit_recent", "space_id", "team_id", "created_at"),
        Index("ix_v3_audit_submission", "space_id", "team_id", "entry_id"),
    )
    action: Mapped[str] = mapped_column(String(64))
    actor_id: Mapped[UUID]
    actor: Mapped[str] = mapped_column(String(128))
    op_slug: Mapped[str | None] = mapped_column(String(80))
    entry_id: Mapped[UUID | None]
    submission_id: Mapped[str | None] = mapped_column(String(160))
    detail: Mapped[str]
    created_at: Mapped[datetime] = created_timestamp()
