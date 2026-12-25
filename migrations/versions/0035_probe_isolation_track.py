"""Add dual-track probe isolation columns to op_snapshots and op_configs."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0035_probe_isolation_track"
down_revision = "0034_api_spaces_lock_policy"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "op_snapshots",
        sa.Column(
            "track",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'main'"),
        ),
    )
    op.create_check_constraint(
        "ck_op_snapshots_track",
        "op_snapshots",
        "track IN ('main','probe_shell')",
    )
    op.create_index(
        "ix_op_snapshots_space_op_track_rev",
        "op_snapshots",
        ["space_id", "op_slug", "track", "rev"],
    )
    op.add_column(
        "op_configs",
        sa.Column(
            "probe_shell_snapshot_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
        ),
    )
    op.create_foreign_key(
        "fk_op_configs_probe_shell_snapshot_id",
        "op_configs",
        "op_snapshots",
        ["probe_shell_snapshot_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_op_configs_probe_shell_snapshot_id", "op_configs", type_="foreignkey"
    )
    op.drop_column("op_configs", "probe_shell_snapshot_id")
    op.drop_index("ix_op_snapshots_space_op_track_rev", table_name="op_snapshots")
    op.drop_constraint("ck_op_snapshots_track", "op_snapshots", type_="check")
    op.drop_column("op_snapshots", "track")
