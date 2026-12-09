"""Allow apex_hub_worker to SELECT audit_events for fair team rotation in claim_job."""

from alembic import op

revision = "0015_worker_audit_select"
down_revision = "0014_auto_governor_worker"
branch_labels = None
depends_on = None

WORKER_ROLE = "apex_hub_worker"


def upgrade() -> None:
    op.execute(f"GRANT SELECT ON TABLE audit_events TO {WORKER_ROLE}")
    op.execute(
        f"CREATE POLICY apex_worker_select ON audit_events "
        f"FOR SELECT TO {WORKER_ROLE} USING (true)"
    )


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS apex_worker_select ON audit_events")
    op.execute(f"REVOKE SELECT ON TABLE audit_events FROM {WORKER_ROLE}")
