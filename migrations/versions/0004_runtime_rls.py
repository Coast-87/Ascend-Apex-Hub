"""Limit API connections to authenticated spaces and teams."""

from alembic import op

revision = "0004_runtime_rls"
down_revision = "0003_versioned_release"

ROLE = "apex_hub_api"
SPACE_TABLES = (
    "spaces",
    "knowledge_revisions",
    "revision_evidence",
    "releases",
    "release_heads",
    "release_entries",
    "release_files",
    "invalidations",
)
TEAM_TABLES = (
    "distillation_batches",
    "proposals",
    "evidence",
    "proposal_evidence",
    "proposal_events",
    "jobs",
    "audit_events",
)
INSERT_ONLY = {"proposal_evidence", "audit_events"}


def upgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'apex_hub_api') THEN
                CREATE ROLE apex_hub_api NOLOGIN NOSUPERUSER NOBYPASSRLS;
            END IF;
        END $$
    """)
    op.execute(f"GRANT USAGE ON SCHEMA public TO {ROLE}")
    op.execute("ALTER TABLE agent_credentials ENABLE ROW LEVEL SECURITY")
    op.execute(f"GRANT SELECT ON TABLE agent_credentials TO {ROLE}")
    op.execute(f"""CREATE POLICY apex_runtime ON agent_credentials FOR SELECT TO {ROLE}
        USING (token_hash = current_setting('apex.token_hash', true))""")
    space = "NULLIF(current_setting('apex.space_id', true), '')::uuid"
    team = "NULLIF(current_setting('apex.team_id', true), '')::uuid"
    for table in SPACE_TABLES:
        column = "id" if table == "spaces" else "space_id"
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"GRANT SELECT ON TABLE {table} TO {ROLE}")
        op.execute(
            f"CREATE POLICY apex_runtime ON {table} FOR SELECT TO {ROLE} USING ({column} = {space})"
        )
    for table in TEAM_TABLES:
        predicate = f"space_id = {space} AND team_id = {team}"
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"GRANT INSERT ON TABLE {table} TO {ROLE}")
        op.execute(
            f"CREATE POLICY apex_runtime_insert ON {table} FOR INSERT TO {ROLE} WITH CHECK ({predicate})"
        )
        if table not in INSERT_ONLY:
            op.execute(f"GRANT SELECT ON TABLE {table} TO {ROLE}")
            op.execute(
                f"CREATE POLICY apex_runtime ON {table} FOR SELECT TO {ROLE} USING ({predicate})"
            )

    op.create_index(
        "ix_audit_action_team_time",
        "audit_events",
        ["action", "space_id", "team_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_audit_action_team_time", table_name="audit_events")
    for table in TEAM_TABLES:
        op.execute(f"DROP POLICY apex_runtime_insert ON {table}")
        op.execute(f"REVOKE INSERT ON TABLE {table} FROM {ROLE}")
    for table in (
        "agent_credentials",
        *SPACE_TABLES,
        *(table for table in TEAM_TABLES if table not in INSERT_ONLY),
    ):
        op.execute(f"DROP POLICY apex_runtime ON {table}")
        op.execute(f"REVOKE SELECT ON TABLE {table} FROM {ROLE}")
    for table in ("agent_credentials", *SPACE_TABLES, *TEAM_TABLES):
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
