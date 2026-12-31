"""Small, workspace-local records. Submitted source lives only in the ledger."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, Index, String, UniqueConstraint, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models import Base, created_timestamp
from app.platform.ledger_models import Batched, Evaluated, TeamRow, Versioned, team_fk


class KnowledgeCandidate(Versioned, TeamRow, Base):
    __tablename__ = "v3_knowledge_candidates"
    __table_args__ = (
        team_fk(),
        Index("ix_v3_candidates", "space_id", "team_id", "status", "created_at"),
    )
    author: Mapped[str]
    data: Mapped[dict] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(16), server_default="pending")
    created_at: Mapped[datetime] = created_timestamp()


class Probe(Evaluated, TeamRow, Base):
    __tablename__ = "v3_probes"
    __table_args__ = (
        team_fk(),
        Index(
            "ix_v3_probes",
            "space_id",
            "team_id",
            "batch_id",
            "problem_version_id",
            "evaluation_round_id",
            "op_slug",
            "key",
        ),
    )
    op_slug: Mapped[str] = mapped_column(String(80))
    key: Mapped[str] = mapped_column(String(64))
    hypothesis: Mapped[str]
    author: Mapped[str]
    owner_id: Mapped[UUID]
    created_at: Mapped[datetime] = created_timestamp()
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    result: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))


class Workspace(Batched, TeamRow, Base):
    __tablename__ = "v3_workspaces"
    __table_args__ = (team_fk(), UniqueConstraint("space_id", "team_id", "batch_id"))
    name: Mapped[str] = mapped_column(String(64), server_default="第一批")
    read_only: Mapped[bool] = mapped_column(server_default=text("false"))
    revision: Mapped[int] = mapped_column(server_default="1")
    mode: Mapped[str] = mapped_column(String(12), server_default="hidden")
    total_points: Mapped[int | None]
    rounds: Mapped[list] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    problem_versions: Mapped[dict] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    team_name: Mapped[str] = mapped_column(server_default="")
    announcement: Mapped[str] = mapped_column(server_default="")
    ops: Mapped[list] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    notes: Mapped[dict] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    standings: Mapped[dict] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    trend: Mapped[list] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    cookie_expiry: Mapped[dict] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    last_warning: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Device(TeamRow, Base):
    __tablename__ = "v3_devices"
    __table_args__ = (team_fk(), UniqueConstraint("space_id", "team_id", "name"))
    name: Mapped[str] = mapped_column(String(80))
    reporter_id: Mapped[UUID]
    occupant: Mapped[str]
    seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class FirstBatchHistory(TeamRow, Base):
    """Read-only projection of v2 evidence. No synthetic receipts or source grants."""

    __tablename__ = "v3_first_batch_history"
    __table_args__ = (
        team_fk(),
        UniqueConstraint("space_id", "team_id", "kind", "legacy_id"),
        CheckConstraint("kind IN ('operator','submission','probe')"),
        Index("ix_v31_history_op", "space_id", "team_id", "op_slug", "created_at"),
    )
    kind: Mapped[str] = mapped_column(String(16))
    op_slug: Mapped[str] = mapped_column(String(80))
    legacy_id: Mapped[UUID]
    data: Mapped[dict] = mapped_column(JSONB)
    created_at: Mapped[datetime] = created_timestamp()
