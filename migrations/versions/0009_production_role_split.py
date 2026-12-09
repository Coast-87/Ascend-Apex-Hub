"""Split least-privilege runtime database role for governance workers."""

from alembic import op

revision = "0009_production_role_split"
down_revision = "0008_agent_labels_and_global_summary"
branch_labels = None
depends_on = None

WORKER_ROLE = "apex_hub_worker"

READ_TABLES = (
    "spaces",
    "memberships",
    "proposals",
    "proposal_evidence",
    "evidence",
    "evidence_verifications",
    "jobs",
    "knowledge_revisions",
    "revision_evidence",
    "releases",
    "release_heads",
    "release_entries",
    "release_files",
    "family_revisions",
    "release_families",
    "invalidations",
    "verification_tasks",
)

INSERT_TABLES = (
    "proposal_events",
    "audit_events",
    "verification_tasks",
    "knowledge_revisions",
    "revision_evidence",
    "releases",
    "release_heads",
    "release_entries",
    "release_files",
    "release_families",
    "publication_outbox",
)

UPDATE_TABLES = (
    "jobs",
    "proposals",
    "release_heads",
    "verification_tasks",
)

RLS_TABLES = (
    "spaces",
    "memberships",
    "proposals",
    "proposal_evidence",
    "evidence",
    "evidence_verifications",
    "jobs",
    "proposal_events",
    "audit_events",
    "knowledge_revisions",
    "revision_evidence",
    "releases",
    "release_heads",
    "release_entries",
    "release_files",
    "family_revisions",
    "release_families",
    "invalidations",
    "publication_outbox",
    "verification_tasks",
)


def upgrade() -> None:
    op.execute(f"""
        DO $$ BEGIN
            IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{WORKER_ROLE}') THEN
                CREATE ROLE {WORKER_ROLE} NOLOGIN NOSUPERUSER NOBYPASSRLS;
            END IF;
        END $$
    """)
    op.execute(f"GRANT USAGE ON SCHEMA public TO {WORKER_ROLE}")

    for table in READ_TABLES:
        op.execute(f"GRANT SELECT ON TABLE {table} TO {WORKER_ROLE}")
    for table in INSERT_TABLES:
        op.execute(f"GRANT INSERT ON TABLE {table} TO {WORKER_ROLE}")
    for table in UPDATE_TABLES:
        op.execute(f"GRANT UPDATE ON TABLE {table} TO {WORKER_ROLE}")

    for table in RLS_TABLES:
        if table in READ_TABLES:
            op.execute(
                f"CREATE POLICY apex_worker_select ON {table} FOR SELECT TO {WORKER_ROLE} USING (true)"
            )
        if table in INSERT_TABLES:
            op.execute(
                f"CREATE POLICY apex_worker_insert ON {table} FOR INSERT TO {WORKER_ROLE} WITH CHECK (true)"
            )
        if table in UPDATE_TABLES:
            op.execute(
                f"CREATE POLICY apex_worker_update ON {table} FOR UPDATE TO {WORKER_ROLE} USING (true) WITH CHECK (true)"
            )


def downgrade() -> None:
    for table in RLS_TABLES:
        if table in UPDATE_TABLES:
            op.execute(f"DROP POLICY IF EXISTS apex_worker_update ON {table}")
        if table in INSERT_TABLES:
            op.execute(f"DROP POLICY IF EXISTS apex_worker_insert ON {table}")
        if table in READ_TABLES:
            op.execute(f"DROP POLICY IF EXISTS apex_worker_select ON {table}")

    for table in UPDATE_TABLES:
        op.execute(f"REVOKE UPDATE ON TABLE {table} FROM {WORKER_ROLE}")
    for table in INSERT_TABLES:
        op.execute(f"REVOKE INSERT ON TABLE {table} FROM {WORKER_ROLE}")
    for table in READ_TABLES:
        op.execute(f"REVOKE SELECT ON TABLE {table} FROM {WORKER_ROLE}")

    op.execute(f"REVOKE USAGE ON SCHEMA public FROM {WORKER_ROLE}")
    op.execute(f"DROP ROLE IF EXISTS {WORKER_ROLE}")
