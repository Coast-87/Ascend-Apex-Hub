from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Space(Base):
    __tablename__ = "spaces"
    __table_args__ = (
        CheckConstraint("sharing_policy = 'private'", name="ck_spaces_sharing_policy"),
    )

    id: Mapped[UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    slug: Mapped[str] = mapped_column(String(80), unique=True)
    sharing_policy: Mapped[str] = mapped_column(String(16), server_default="private")
    policy_version: Mapped[int] = mapped_column(server_default="1")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


def uuid_primary_key():
    return mapped_column(primary_key=True, server_default=text("gen_random_uuid()"))


def created_timestamp():
    return mapped_column(DateTime(timezone=True), server_default=text("now()"))


class Team(Base):
    __tablename__ = "teams"

    id: Mapped[UUID] = uuid_primary_key()
    slug: Mapped[str] = mapped_column(String(80), unique=True)
    created_at: Mapped[datetime] = created_timestamp()


class Membership(Base):
    __tablename__ = "memberships"
    __table_args__ = (
        UniqueConstraint("space_id", name="uq_memberships_private_space"),
        CheckConstraint(
            "role IN ('contributor', 'maintainer')", name="ck_memberships_role"
        ),
    )

    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id"), primary_key=True)
    team_id: Mapped[UUID] = mapped_column(ForeignKey("teams.id"), primary_key=True)
    role: Mapped[str] = mapped_column(String(24), server_default="contributor")


class AgentCredential(Base):
    __tablename__ = "agent_credentials"
    __table_args__ = (
        ForeignKeyConstraint(
            ["space_id", "team_id"], ["memberships.space_id", "memberships.team_id"]
        ),
        UniqueConstraint("space_id", "team_id", "id"),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID]
    team_id: Mapped[UUID]
    label: Mapped[str | None] = mapped_column(String(80))
    owner_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    scopes: Mapped[list[str]] = mapped_column(ARRAY(String(48)))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_client_ip: Mapped[str | None] = mapped_column(String(64))
    last_user_agent: Mapped[str | None] = mapped_column(String(200))
    last_endpoint: Mapped[str | None] = mapped_column(String(120))
    request_count: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0")
    )
    created_at: Mapped[datetime] = created_timestamp()


class UserMembership(Base):
    __tablename__ = "user_memberships"
    __table_args__ = (
        ForeignKeyConstraint(
            ["space_id", "team_id"],
            ["memberships.space_id", "memberships.team_id"],
            name="fk_user_memberships_team",
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "role IN ('reader', 'contributor', 'maintainer')",
            name="ck_user_memberships_role",
        ),
    )

    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    space_id: Mapped[UUID] = mapped_column(primary_key=True)
    team_id: Mapped[UUID] = mapped_column(primary_key=True)
    role: Mapped[str] = mapped_column(
        String(24), nullable=False, server_default=text("'contributor'")
    )
    created_at: Mapped[datetime] = created_timestamp()


class UserSession(Base):
    __tablename__ = "user_sessions"
    __table_args__ = (Index("ix_user_sessions_user_id", "user_id"),)

    id: Mapped[UUID] = uuid_primary_key()
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    active_space_id: Mapped[UUID | None]
    active_team_id: Mapped[UUID | None]
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_client_ip: Mapped[str | None] = mapped_column(String(64))
    last_user_agent: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = created_timestamp()


class DistillationBatch(Base):
    __tablename__ = "distillation_batches"
    __table_args__ = (
        ForeignKeyConstraint(
            ["space_id", "team_id", "actor_id"],
            [
                "agent_credentials.space_id",
                "agent_credentials.team_id",
                "agent_credentials.id",
            ],
        ),
        UniqueConstraint("space_id", "team_id", "id"),
        UniqueConstraint("space_id", "team_id", "idempotency_key"),
        UniqueConstraint("space_id", "team_id", "workspace_id", "round_id"),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID]
    team_id: Mapped[UUID]
    actor_id: Mapped[UUID]
    workspace_id: Mapped[UUID]
    round_id: Mapped[str] = mapped_column(String(96))
    idempotency_key: Mapped[str] = mapped_column(String(160))
    payload_hash: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict] = mapped_column(JSONB)
    created_at: Mapped[datetime] = created_timestamp()


class Proposal(Base):
    __tablename__ = "proposals"
    __table_args__ = (
        ForeignKeyConstraint(
            ["space_id", "team_id", "actor_id"],
            [
                "agent_credentials.space_id",
                "agent_credentials.team_id",
                "agent_credentials.id",
            ],
        ),
        ForeignKeyConstraint(
            ["space_id", "team_id", "batch_id"],
            [
                "distillation_batches.space_id",
                "distillation_batches.team_id",
                "distillation_batches.id",
            ],
        ),
        UniqueConstraint("space_id", "team_id", "id"),
        UniqueConstraint("space_id", "team_id", "idempotency_key"),
        Index("ix_proposals_batch", "space_id", "team_id", "batch_id"),
        CheckConstraint(
            "status IN ('pending','reviewing','accepted','rejected','disputed','needs_evidence')",
            name="ck_proposals_status",
        ),
        CheckConstraint(
            "base_release IS NULL OR base_release > 0", name="ck_proposals_base_release"
        ),
        CheckConstraint(
            "expected_revision IS NULL OR expected_revision > 0",
            name="ck_proposals_expected_revision",
        ),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID]
    team_id: Mapped[UUID]
    actor_id: Mapped[UUID]
    batch_id: Mapped[UUID | None]
    idempotency_key: Mapped[str] = mapped_column(String(160))
    base_release: Mapped[int | None]
    expected_revision: Mapped[int | None]
    published_release: Mapped[int | None]
    payload_hash: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(24), server_default="pending")
    created_at: Mapped[datetime] = created_timestamp()


class Evidence(Base):
    __tablename__ = "evidence"
    __table_args__ = (
        ForeignKeyConstraint(
            ["space_id", "team_id", "actor_id"],
            [
                "agent_credentials.space_id",
                "agent_credentials.team_id",
                "agent_credentials.id",
            ],
        ),
        UniqueConstraint("space_id", "team_id", "id"),
        UniqueConstraint("space_id", "team_id", "idempotency_key"),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID]
    team_id: Mapped[UUID]
    actor_id: Mapped[UUID]
    idempotency_key: Mapped[str] = mapped_column(String(160))
    payload_hash: Mapped[str] = mapped_column(String(64))
    artifact_sha256: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict] = mapped_column(JSONB)
    created_at: Mapped[datetime] = created_timestamp()


class EvidenceVerification(Base):
    __tablename__ = "evidence_verifications"
    __table_args__ = (
        ForeignKeyConstraint(
            ["space_id", "team_id", "evidence_id"],
            ["evidence.space_id", "evidence.team_id", "evidence.id"],
        ),
    )

    evidence_id: Mapped[UUID] = mapped_column(primary_key=True)
    space_id: Mapped[UUID]
    team_id: Mapped[UUID]
    reason: Mapped[str] = mapped_column(String(1000))
    created_at: Mapped[datetime] = created_timestamp()


class ProposalEvidence(Base):
    __tablename__ = "proposal_evidence"
    __table_args__ = (
        ForeignKeyConstraint(
            ["space_id", "team_id", "proposal_id"],
            ["proposals.space_id", "proposals.team_id", "proposals.id"],
        ),
        ForeignKeyConstraint(
            ["space_id", "team_id", "evidence_id"],
            ["evidence.space_id", "evidence.team_id", "evidence.id"],
        ),
    )

    proposal_id: Mapped[UUID] = mapped_column(primary_key=True)
    evidence_id: Mapped[UUID] = mapped_column(primary_key=True)
    space_id: Mapped[UUID]
    team_id: Mapped[UUID]


class ProposalEvent(Base):
    __tablename__ = "proposal_events"
    __table_args__ = (
        ForeignKeyConstraint(
            ["space_id", "team_id", "proposal_id"],
            ["proposals.space_id", "proposals.team_id", "proposals.id"],
        ),
        Index(
            "ix_proposal_events_proposal",
            "space_id",
            "team_id",
            "proposal_id",
            "created_at",
        ),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID]
    team_id: Mapped[UUID]
    proposal_id: Mapped[UUID]
    state: Mapped[str] = mapped_column(String(24))
    reason_code: Mapped[str] = mapped_column(String(64))
    request_id: Mapped[UUID | None]
    created_at: Mapped[datetime] = created_timestamp()


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["space_id", "team_id", "proposal_id"],
            ["proposals.space_id", "proposals.team_id", "proposals.id"],
        ),
        Index("ix_jobs_available", "status", "available_at", "priority", "created_at"),
        Index("ix_jobs_lease", "status", "lease_until"),
        CheckConstraint(
            "status IN ('pending','running','completed','dead')", name="ck_jobs_status"
        ),
        CheckConstraint("attempts >= 0 AND max_attempts > 0", name="ck_jobs_attempts"),
        CheckConstraint(
            "(status = 'running') = (lease_token IS NOT NULL AND lease_until IS NOT NULL)",
            name="ck_jobs_lease",
        ),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID]
    team_id: Mapped[UUID]
    proposal_id: Mapped[UUID]
    job_key: Mapped[str] = mapped_column(String(128), unique=True)
    status: Mapped[str] = mapped_column(String(16), server_default="pending")
    available_at: Mapped[datetime] = created_timestamp()
    priority: Mapped[int] = mapped_column(server_default="0")
    attempts: Mapped[int] = mapped_column(server_default="0")
    max_attempts: Mapped[int] = mapped_column(server_default="5")
    lease_token: Mapped[UUID | None]
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(String(256))
    created_at: Mapped[datetime] = created_timestamp()


class AuditEvent(Base):
    __tablename__ = "audit_events"
    __table_args__ = (
        Index(
            "ix_audit_action_team_time", "action", "space_id", "team_id", "created_at"
        ),
        ForeignKeyConstraint(
            ["space_id", "team_id"], ["memberships.space_id", "memberships.team_id"]
        ),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID]
    team_id: Mapped[UUID]
    actor_id: Mapped[UUID | None]
    action: Mapped[str] = mapped_column(String(48))
    entity_id: Mapped[UUID]
    details: Mapped[dict] = mapped_column(JSONB)
    request_id: Mapped[UUID | None]
    created_at: Mapped[datetime] = created_timestamp()


class McpOAuthClient(Base):
    __tablename__ = "mcp_oauth_clients"

    id: Mapped[str] = mapped_column(String(48), primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    redirect_uris: Mapped[list[str]] = mapped_column(ARRAY(String(512)))
    auth_method: Mapped[str] = mapped_column(String(24))
    secret_hash: Mapped[str | None] = mapped_column(String(64))
    allow_refresh: Mapped[bool]
    created_at: Mapped[datetime] = created_timestamp()


class McpOAuthGrant(Base):
    __tablename__ = "mcp_oauth_grants"
    __table_args__ = (
        ForeignKeyConstraint(
            ["space_id", "team_id", "agent_id"],
            [
                "agent_credentials.space_id",
                "agent_credentials.team_id",
                "agent_credentials.id",
            ],
            ondelete="CASCADE",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    client_id: Mapped[str] = mapped_column(ForeignKey("mcp_oauth_clients.id"))
    space_id: Mapped[UUID]
    team_id: Mapped[UUID]
    agent_id: Mapped[UUID]
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    scopes: Mapped[list[str]] = mapped_column(ARRAY(String(48)))
    resource: Mapped[str] = mapped_column(String(512))
    redirect_uri: Mapped[str] = mapped_column(String(512))
    challenge: Mapped[str] = mapped_column(String(43))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class McpOAuthToken(Base):
    __tablename__ = "mcp_oauth_tokens"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('code','access','refresh')", name="ck_mcp_oauth_token_kind"
        ),
    )

    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    grant_id: Mapped[UUID] = mapped_column(
        ForeignKey("mcp_oauth_grants.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(String(16))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
