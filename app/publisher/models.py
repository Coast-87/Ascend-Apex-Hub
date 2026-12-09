from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models import Base


class KnowledgeRevision(Base):
    __tablename__ = "knowledge_revisions"
    __table_args__ = (
        CheckConstraint("revision > 0", name="ck_knowledge_revisions_revision"),
        CheckConstraint(
            "grade IN ('L1', 'L2', 'UNVERIFIED')", name="ck_knowledge_revisions_grade"
        ),
        CheckConstraint(
            "enforcement IN ('advice', 'conditional_warn', 'hard_ban', 'protected_rule')",
            name="ck_knowledge_revisions_enforcement",
        ),
    )

    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id"), primary_key=True)
    entry_id: Mapped[UUID] = mapped_column(primary_key=True)
    revision: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    payload: Mapped[dict] = mapped_column(JSONB)
    grade: Mapped[str] = mapped_column(String(16))
    enforcement: Mapped[str] = mapped_column(String(20))
    content_hash: Mapped[str] = mapped_column(String(64))
    evidence_links: Mapped[list["RevisionEvidence"]] = relationship(
        lazy="selectin", viewonly=True
    )


class RevisionEvidence(Base):
    __tablename__ = "revision_evidence"
    __table_args__ = (
        ForeignKeyConstraint(
            ["space_id", "entry_id", "revision"],
            [
                "knowledge_revisions.space_id",
                "knowledge_revisions.entry_id",
                "knowledge_revisions.revision",
            ],
            name="fk_revision_evidence_revision",
        ),
        ForeignKeyConstraint(
            ["space_id", "team_id", "evidence_id"],
            ["evidence.space_id", "evidence.team_id", "evidence.id"],
            name="fk_revision_evidence_evidence",
        ),
    )

    space_id: Mapped[UUID] = mapped_column(primary_key=True)
    entry_id: Mapped[UUID] = mapped_column(primary_key=True)
    revision: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    evidence_id: Mapped[UUID] = mapped_column(primary_key=True)
    team_id: Mapped[UUID]


class Release(Base):
    __tablename__ = "releases"
    __table_args__ = (
        CheckConstraint("seq > 0", name="ck_releases_seq"),
        CheckConstraint(
            "(seq = 1 AND parent_seq IS NULL) OR "
            "(seq > 1 AND parent_seq IS NOT NULL AND parent_seq = seq - 1)",
            name="ck_releases_parent_seq",
        ),
        ForeignKeyConstraint(
            ["space_id", "parent_seq"],
            ["releases.space_id", "releases.seq"],
            name="fk_releases_parent",
        ),
        CheckConstraint("policy_version > 0", name="ck_releases_policy_version"),
    )

    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id"), primary_key=True)
    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    parent_seq: Mapped[int | None] = mapped_column(BigInteger)
    policy_version: Mapped[int] = mapped_column(BigInteger)
    manifest: Mapped[dict] = mapped_column(JSONB)
    manifest_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


class ReleaseHead(Base):
    __tablename__ = "release_heads"
    __table_args__ = (
        ForeignKeyConstraint(
            ["space_id", "head_seq"],
            ["releases.space_id", "releases.seq"],
            name="fk_release_heads_release",
        ),
        CheckConstraint("invalidation_epoch >= 0", name="ck_release_heads_epoch"),
    )

    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id"), primary_key=True)
    head_seq: Mapped[int | None] = mapped_column(BigInteger)
    invalidation_epoch: Mapped[int] = mapped_column(
        BigInteger, server_default=text("0")
    )


class ReleaseKnowledge(Base):
    __tablename__ = "release_entries"
    __table_args__ = (
        ForeignKeyConstraint(
            ["space_id", "release_seq"],
            ["releases.space_id", "releases.seq"],
            name="fk_release_entries_release",
        ),
        ForeignKeyConstraint(
            ["space_id", "entry_id", "revision"],
            [
                "knowledge_revisions.space_id",
                "knowledge_revisions.entry_id",
                "knowledge_revisions.revision",
            ],
            name="fk_release_entries_revision",
        ),
        UniqueConstraint(
            "space_id",
            "release_seq",
            "entry_id",
            "revision",
            name="uq_release_entries_revision",
        ),
    )

    space_id: Mapped[UUID] = mapped_column(primary_key=True)
    release_seq: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    entry_id: Mapped[UUID] = mapped_column(primary_key=True)
    revision: Mapped[int] = mapped_column(BigInteger)


class FamilyRevision(Base):
    __tablename__ = "family_revisions"
    __table_args__ = (
        CheckConstraint(
            "slug ~ '^[a-z][a-z0-9]*(-[a-z0-9]+)*$'", name="ck_family_revisions_slug"
        ),
        CheckConstraint("revision > 0", name="ck_family_revisions_revision"),
        CheckConstraint(
            "octet_length(template) BETWEEN 1 AND 65536",
            name="ck_family_revisions_template_size",
        ),
    )

    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id"), primary_key=True)
    slug: Mapped[str] = mapped_column(String(63), primary_key=True)
    revision: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    display_name: Mapped[str] = mapped_column(String(96))
    keywords: Mapped[list[str]] = mapped_column(JSONB)
    examples: Mapped[list[str]] = mapped_column(JSONB)
    template: Mapped[str] = mapped_column(Text)
    content_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


class ReleaseFamily(Base):
    __tablename__ = "release_families"
    __table_args__ = (
        ForeignKeyConstraint(
            ["space_id", "release_seq"],
            ["releases.space_id", "releases.seq"],
            name="fk_release_families_release",
        ),
        ForeignKeyConstraint(
            ["space_id", "slug", "revision"],
            [
                "family_revisions.space_id",
                "family_revisions.slug",
                "family_revisions.revision",
            ],
            name="fk_release_families_revision",
        ),
    )

    space_id: Mapped[UUID] = mapped_column(primary_key=True)
    release_seq: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    slug: Mapped[str] = mapped_column(String(63), primary_key=True)
    revision: Mapped[int] = mapped_column(BigInteger)


class ReleaseFile(Base):
    __tablename__ = "release_files"
    __table_args__ = (
        ForeignKeyConstraint(
            ["space_id", "release_seq"],
            ["releases.space_id", "releases.seq"],
            name="fk_release_files_release",
        ),
        ForeignKeyConstraint(
            ["space_id", "release_seq", "entry_id", "revision"],
            [
                "release_entries.space_id",
                "release_entries.release_seq",
                "release_entries.entry_id",
                "release_entries.revision",
            ],
            name="fk_release_files_revision",
        ),
        CheckConstraint(
            "(entry_id IS NULL) = (revision IS NULL)", name="ck_release_files_revision"
        ),
        CheckConstraint(
            "(file_id IN ('index', 'quickref')) = (entry_id IS NULL)",
            name="ck_release_files_file_id",
        ),
        UniqueConstraint(
            "space_id", "release_seq", "path", name="uq_release_files_path"
        ),
    )

    space_id: Mapped[UUID] = mapped_column(primary_key=True)
    release_seq: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    file_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    entry_id: Mapped[UUID | None] = mapped_column()
    revision: Mapped[int | None] = mapped_column(BigInteger)
    path: Mapped[str] = mapped_column(String(160))
    content_type: Mapped[str] = mapped_column(String(32))
    sha256: Mapped[str] = mapped_column(String(64))
    content: Mapped[bytes] = mapped_column(LargeBinary)


class Invalidation(Base):
    __tablename__ = "invalidations"
    __table_args__ = (
        ForeignKeyConstraint(
            ["space_id", "entry_id", "revision"],
            [
                "knowledge_revisions.space_id",
                "knowledge_revisions.entry_id",
                "knowledge_revisions.revision",
            ],
            name="fk_invalidations_revision",
        ),
        CheckConstraint("epoch > 0", name="ck_invalidations_epoch"),
        UniqueConstraint(
            "space_id", "entry_id", "revision", name="uq_invalidations_revision"
        ),
    )

    space_id: Mapped[UUID] = mapped_column(primary_key=True)
    epoch: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    entry_id: Mapped[UUID] = mapped_column()
    revision: Mapped[int] = mapped_column(BigInteger)
    reason: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )


class PublicationOutbox(Base):
    __tablename__ = "publication_outbox"
    __table_args__ = (
        ForeignKeyConstraint(
            ["space_id", "release_seq"],
            ["releases.space_id", "releases.seq"],
            name="fk_publication_outbox_release",
        ),
        ForeignKeyConstraint(
            ["space_id", "invalidation_epoch"],
            ["invalidations.space_id", "invalidations.epoch"],
            name="fk_publication_outbox_invalidation",
        ),
        CheckConstraint(
            "(event_type IN ('release', 'rollback') AND release_seq IS NOT NULL AND invalidation_epoch IS NULL)"
            " OR (event_type = 'invalidation' AND release_seq IS NULL AND invalidation_epoch IS NOT NULL)",
            name="ck_publication_outbox_event",
        ),
        UniqueConstraint(
            "space_id", "release_seq", name="uq_publication_outbox_release"
        ),
        UniqueConstraint(
            "space_id", "invalidation_epoch", name="uq_publication_outbox_epoch"
        ),
    )

    id: Mapped[UUID] = mapped_column(
        primary_key=True, server_default=text("gen_random_uuid()")
    )
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id"))
    event_type: Mapped[str] = mapped_column(String(16))
    release_seq: Mapped[int | None] = mapped_column(BigInteger)
    invalidation_epoch: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
