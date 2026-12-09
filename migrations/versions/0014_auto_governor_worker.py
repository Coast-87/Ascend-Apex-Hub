"""Allow autonomous governor worker to record auto-verified direct measurements."""

from alembic import op

revision = "0014_auto_governor_worker"
down_revision = "0013_connection_tracking"
branch_labels = None
depends_on = None

WORKER_ROLE = "apex_hub_worker"


def upgrade() -> None:
    op.execute(f"GRANT INSERT ON TABLE evidence_verifications TO {WORKER_ROLE}")
    op.execute(
        f"CREATE POLICY apex_worker_insert ON evidence_verifications "
        f"FOR INSERT TO {WORKER_ROLE} WITH CHECK (true)"
    )


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS apex_worker_insert ON evidence_verifications")
    op.execute(f"REVOKE INSERT ON TABLE evidence_verifications FROM {WORKER_ROLE}")
