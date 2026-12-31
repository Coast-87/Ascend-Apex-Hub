"""Team accounts and invitations."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.models import Base, created_timestamp, uuid_primary_key


class User(Base):
    """Mirror of the 0012 `users` table so foreign keys to `users.id` resolve cleanly."""

    __tablename__ = "users"

    id: Mapped[UUID] = uuid_primary_key()
    username: Mapped[str] = mapped_column(String(80), unique=True)
    display_name: Mapped[str] = mapped_column(String(80))
    password_hash: Mapped[str] = mapped_column(String(256))
    is_global_admin: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    disabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = created_timestamp()


class TeamInvite(Base):
    __tablename__ = "team_invites"
    __table_args__ = (
        CheckConstraint(
            "role IN ('reader','contributor','maintainer')",
            name="ck_team_invites_role",
        ),
        CheckConstraint("max_uses > 0", name="ck_team_invites_max_uses"),
        CheckConstraint("used_count >= 0", name="ck_team_invites_used_count"),
        Index("ix_team_invites_space", "space_id", "created_at"),
    )

    id: Mapped[UUID] = uuid_primary_key()
    space_id: Mapped[UUID] = mapped_column(ForeignKey("spaces.id", ondelete="CASCADE"))
    team_id: Mapped[UUID] = mapped_column(ForeignKey("teams.id", ondelete="CASCADE"))
    code_hash: Mapped[str] = mapped_column(String(64), unique=True)
    role: Mapped[str] = mapped_column(String(24), server_default=text("'contributor'"))
    max_uses: Mapped[int] = mapped_column(Integer, server_default=text("10"))
    used_count: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL")
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = created_timestamp()
