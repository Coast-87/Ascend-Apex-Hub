"""Allow apex_hub_worker to lock spaces rows (SELECT ... FOR UPDATE) during publication."""

from alembic import op

revision = "0017_worker_spaces_lock"
down_revision = "0016_worker_returning_selects"
branch_labels = None
depends_on = None

WORKER_ROLE = "apex_hub_worker"


def upgrade() -> None:
    op.execute(f"GRANT UPDATE ON TABLE spaces TO {WORKER_ROLE}")
    op.execute(
        f"CREATE POLICY apex_worker_update ON spaces "
        f"FOR UPDATE TO {WORKER_ROLE} USING (true) WITH CHECK (true)"
    )


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS apex_worker_update ON spaces")
    op.execute(f"REVOKE UPDATE ON TABLE spaces FROM {WORKER_ROLE}")
