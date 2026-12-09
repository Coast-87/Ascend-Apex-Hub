"""Grant RLS-scoped permissions for maintainer web actions and activity views."""

from alembic import op

revision = "0007_maintainer_web_actions"
down_revision = "0006_family_registry"
branch_labels = None
depends_on = None

ROLE = "apex_hub_api"

SPACE_INSERT_TABLES = (
    "releases",
    "release_heads",
    "release_entries",
    "release_files",
    "family_revisions",
    "release_families",
    "invalidations",
    "publication_outbox",
)


def upgrade() -> None:
    space = "NULLIF(current_setting('apex.space_id', true), '')::uuid"
    team = "NULLIF(current_setting('apex.team_id', true), '')::uuid"
    team_pred = f"space_id = {space} AND team_id = {team}"

    # Read access to own team row, membership row, and team audit events
    op.execute("ALTER TABLE teams ENABLE ROW LEVEL SECURITY")
    op.execute(f"GRANT SELECT ON TABLE teams TO {ROLE}")
    op.execute(
        f"CREATE POLICY apex_runtime_team_select ON teams FOR SELECT TO {ROLE} USING (id = {team})"
    )

    op.execute("ALTER TABLE memberships ENABLE ROW LEVEL SECURITY")
    op.execute(f"GRANT SELECT ON TABLE memberships TO {ROLE}")
    op.execute(
        f"CREATE POLICY apex_runtime_membership_select ON memberships FOR SELECT TO {ROLE} USING ({team_pred})"
    )

    op.execute(f"GRANT SELECT ON TABLE audit_events TO {ROLE}")
    op.execute(
        f"CREATE POLICY apex_runtime_audit_select ON audit_events FOR SELECT TO {ROLE} USING ({team_pred})"
    )

    # Evidence verifications: SELECT + INSERT for own team
    op.execute("ALTER TABLE evidence_verifications ENABLE ROW LEVEL SECURITY")
    op.execute(f"GRANT SELECT, INSERT ON TABLE evidence_verifications TO {ROLE}")
    op.execute(
        f"CREATE POLICY apex_runtime_ev_select ON evidence_verifications FOR SELECT TO {ROLE} USING ({team_pred})"
    )
    op.execute(
        f"CREATE POLICY apex_runtime_ev_insert ON evidence_verifications FOR INSERT TO {ROLE} WITH CHECK ({team_pred})"
    )

    # Update proposals and jobs (for requeue / approve_family) within own team
    for table in ("proposals", "jobs"):
        op.execute(f"GRANT UPDATE ON TABLE {table} TO {ROLE}")
        op.execute(
            f"CREATE POLICY apex_runtime_update ON {table} FOR UPDATE TO {ROLE} USING ({team_pred}) WITH CHECK ({team_pred})"
        )

    # Space-scoped publication tables for maintainer actions (approve_family, invalidate, rollback)
    op.execute("ALTER TABLE publication_outbox ENABLE ROW LEVEL SECURITY")
    op.execute(f"GRANT SELECT ON TABLE publication_outbox TO {ROLE}")
    op.execute(
        f"CREATE POLICY apex_runtime_outbox_select ON publication_outbox FOR SELECT TO {ROLE} USING (space_id = {space})"
    )

    for table in SPACE_INSERT_TABLES:
        op.execute(f"GRANT INSERT ON TABLE {table} TO {ROLE}")
        op.execute(
            f"CREATE POLICY apex_runtime_space_insert ON {table} FOR INSERT TO {ROLE} WITH CHECK (space_id = {space})"
        )

    op.execute(f"GRANT UPDATE ON TABLE release_heads TO {ROLE}")
    op.execute(
        f"CREATE POLICY apex_runtime_heads_update ON release_heads FOR UPDATE TO {ROLE} USING (space_id = {space}) WITH CHECK (space_id = {space})"
    )


def downgrade() -> None:
    op.execute("DROP POLICY apex_runtime_heads_update ON release_heads")
    op.execute(f"REVOKE UPDATE ON TABLE release_heads FROM {ROLE}")

    for table in SPACE_INSERT_TABLES:
        op.execute(f"DROP POLICY apex_runtime_space_insert ON {table}")
        op.execute(f"REVOKE INSERT ON TABLE {table} FROM {ROLE}")

    op.execute("DROP POLICY apex_runtime_outbox_select ON publication_outbox")
    op.execute(f"REVOKE SELECT ON TABLE publication_outbox FROM {ROLE}")
    op.execute("ALTER TABLE publication_outbox DISABLE ROW LEVEL SECURITY")

    for table in ("proposals", "jobs"):
        op.execute(f"DROP POLICY apex_runtime_update ON {table}")
        op.execute(f"REVOKE UPDATE ON TABLE {table} FROM {ROLE}")

    op.execute("DROP POLICY apex_runtime_ev_insert ON evidence_verifications")
    op.execute("DROP POLICY apex_runtime_ev_select ON evidence_verifications")
    op.execute(f"REVOKE SELECT, INSERT ON TABLE evidence_verifications FROM {ROLE}")
    op.execute("ALTER TABLE evidence_verifications DISABLE ROW LEVEL SECURITY")

    op.execute("DROP POLICY apex_runtime_audit_select ON audit_events")
    op.execute(f"REVOKE SELECT ON TABLE audit_events FROM {ROLE}")

    op.execute("DROP POLICY apex_runtime_membership_select ON memberships")
    op.execute(f"REVOKE SELECT ON TABLE memberships FROM {ROLE}")
    op.execute("ALTER TABLE memberships DISABLE ROW LEVEL SECURITY")

    op.execute("DROP POLICY apex_runtime_team_select ON teams")
    op.execute(f"REVOKE SELECT ON TABLE teams FROM {ROLE}")
    op.execute("ALTER TABLE teams DISABLE ROW LEVEL SECURITY")
