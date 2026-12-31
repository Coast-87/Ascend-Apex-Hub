"""Add a per-batch write flag. Archiving is a separate admin action."""

import sqlalchemy as sa
from alembic import op

revision = "0042_workspace_read_only"
down_revision = "0041_competition_batches"


def upgrade():
    op.add_column(
        "v3_workspaces",
        sa.Column("read_only", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    # Compose with the existing tenant policies. SELECT remains available for
    # history, while only the administrator may change the archive flag.
    op.execute("""
        CREATE POLICY writable_batch_update ON v3_workspaces
        AS RESTRICTIVE FOR UPDATE TO apex_hub_api, apex_hub_worker
        USING (NOT read_only) WITH CHECK (NOT read_only)
    """)
    op.execute("""
        CREATE POLICY writable_batch_insert ON v3_workspaces
        AS RESTRICTIVE FOR INSERT TO apex_hub_api
        WITH CHECK (NOT read_only)
    """)


def downgrade():
    op.execute("DROP POLICY writable_batch_insert ON v3_workspaces")
    op.execute("DROP POLICY writable_batch_update ON v3_workspaces")
    op.drop_column("v3_workspaces", "read_only")
