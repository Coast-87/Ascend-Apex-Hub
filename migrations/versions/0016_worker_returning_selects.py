"""Grant SELECT on proposal_events and publication_outbox to apex_hub_worker for ORM INSERT RETURNING."""

from alembic import op

revision = "0016_worker_returning_selects"
down_revision = "0015_worker_audit_select"
branch_labels = None
depends_on = None

WORKER_ROLE = "apex_hub_worker"


def upgrade() -> None:
    for table in ("proposal_events", "publication_outbox"):
        op.execute(f"GRANT SELECT ON TABLE {table} TO {WORKER_ROLE}")
        op.execute(
            f"CREATE POLICY apex_worker_select ON {table} "
            f"FOR SELECT TO {WORKER_ROLE} USING (true)"
        )


def downgrade() -> None:
    for table in ("proposal_events", "publication_outbox"):
        op.execute(f"DROP POLICY IF EXISTS apex_worker_select ON {table}")
        op.execute(f"REVOKE SELECT ON TABLE {table} FROM {WORKER_ROLE}")
