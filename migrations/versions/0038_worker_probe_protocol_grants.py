"""Grant apex_hub_worker minimal privileges for probe lease expiration."""

from alembic import op

revision = "0038_worker_probe_protocol_grants"
down_revision = "0037_probe_protocol"
branch_labels = None
depends_on = None

WORKER_ROLE = "apex_hub_worker"


def upgrade() -> None:
    op.execute(f"GRANT SELECT ON probe_attempts TO {WORKER_ROLE}")
    op.execute(f"GRANT UPDATE (state) ON probe_attempts TO {WORKER_ROLE}")
    op.execute(
        f"CREATE POLICY probe_attempts_worker_select ON probe_attempts "
        f"FOR SELECT TO {WORKER_ROLE} USING (true)"
    )
    # Note: PostgreSQL ORs permissive USING and WITH CHECK clauses separately,
    # so these policies limit OLD to ('reserved','claimed') and NEW to ('released','uncertain')
    # (blocking 'consumed' and already-settled rows); exact pairwise mapping is enforced in expire_attempts().
    op.execute(
        f"CREATE POLICY probe_attempts_worker_expire_reserved ON probe_attempts "
        f"FOR UPDATE TO {WORKER_ROLE} "
        f"USING (state = 'reserved') "
        f"WITH CHECK (state = 'released')"
    )
    op.execute(
        f"CREATE POLICY probe_attempts_worker_expire_claimed ON probe_attempts "
        f"FOR UPDATE TO {WORKER_ROLE} "
        f"USING (state = 'claimed') "
        f"WITH CHECK (state = 'uncertain')"
    )
    # expire_attempts() appends a lease_expired audit event via ORM INSERT ... RETURNING.
    op.execute(f"GRANT SELECT, INSERT ON probe_events TO {WORKER_ROLE}")
    op.execute(
        f"CREATE POLICY probe_events_worker_select ON probe_events "
        f"FOR SELECT TO {WORKER_ROLE} "
        f"USING (kind IN ('transition', 'judge_transition'))"
    )
    op.execute(
        f"CREATE POLICY probe_events_worker_insert ON probe_events "
        f"FOR INSERT TO {WORKER_ROLE} "
        f"WITH CHECK (kind IN ('transition', 'judge_transition') "
        f"AND payload->>'reason' = 'lease_expired' "
        f"AND payload->>'state' IN ('released', 'uncertain'))"
    )


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS probe_events_worker_insert ON probe_events")
    op.execute("DROP POLICY IF EXISTS probe_events_worker_select ON probe_events")
    op.execute(f"REVOKE SELECT, INSERT ON probe_events FROM {WORKER_ROLE}")
    op.execute(
        "DROP POLICY IF EXISTS probe_attempts_worker_expire_claimed ON probe_attempts"
    )
    op.execute(
        "DROP POLICY IF EXISTS probe_attempts_worker_expire_reserved ON probe_attempts"
    )
    op.execute("DROP POLICY IF EXISTS probe_attempts_worker_select ON probe_attempts")
    op.execute(f"REVOKE UPDATE (state) ON probe_attempts FROM {WORKER_ROLE}")
    op.execute(f"REVOKE SELECT ON probe_attempts FROM {WORKER_ROLE}")
