"""Create private knowledge spaces."""

import sqlalchemy as sa
from alembic import op

revision = "0001_create_spaces"
down_revision = None


def upgrade() -> None:
    op.create_table(
        "spaces",
        sa.Column(
            "id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False
        ),
        sa.Column("slug", sa.String(80), nullable=False),
        sa.Column(
            "sharing_policy", sa.String(16), server_default="private", nullable=False
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "sharing_policy = 'private'", name="ck_spaces_sharing_policy"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("slug"),
    )


def downgrade() -> None:
    op.drop_table("spaces")
