"""Add persistent agent labels and global read-only team overview helper."""

import sqlalchemy as sa
from alembic import op

revision = "0008_agent_labels_and_global_summary"
down_revision = "0007_maintainer_web_actions"
branch_labels = None
depends_on = None

ROLE = "apex_hub_api"


def upgrade() -> None:
    op.add_column(
        "agent_credentials",
        sa.Column("label", sa.String(length=80), nullable=True),
    )

    op.execute("""
        CREATE OR REPLACE FUNCTION hub_team_agent_labels()
        RETURNS TABLE(actor_id uuid, label text)
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $$
            SELECT ac.id AS actor_id, ac.label::text AS label
            FROM agent_credentials ac
            WHERE ac.space_id = NULLIF(current_setting('apex.space_id', true), '')::uuid
              AND ac.team_id = NULLIF(current_setting('apex.team_id', true), '')::uuid
              AND ac.label IS NOT NULL
        $$
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION hub_set_agent_label(p_actor_id uuid, p_label text)
        RETURNS boolean
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $$
        DECLARE
            updated_count integer;
        BEGIN
            UPDATE agent_credentials
            SET label = NULLIF(btrim(p_label), '')
            WHERE id = p_actor_id
              AND space_id = NULLIF(current_setting('apex.space_id', true), '')::uuid
              AND team_id = NULLIF(current_setting('apex.team_id', true), '')::uuid;
            GET DIAGNOSTICS updated_count = ROW_COUNT;
            RETURN updated_count > 0;
        END;
        $$
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION hub_global_overview()
        RETURNS jsonb
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $$
            SELECT COALESCE(
                jsonb_agg(
                    jsonb_build_object(
                        'space_id', m.space_id,
                        'space_slug', s.slug,
                        'team_id', m.team_id,
                        'team_slug', t.slug,
                        'role', m.role,
                        'head_seq', COALESCE(rh.head_seq, 0),
                        'invalidation_epoch', COALESCE(rh.invalidation_epoch, 0),
                        'queue', jsonb_build_object(
                            'pending', (SELECT count(*) FROM jobs j WHERE j.space_id = m.space_id AND j.team_id = m.team_id AND j.status = 'pending'),
                            'running', (SELECT count(*) FROM jobs j WHERE j.space_id = m.space_id AND j.team_id = m.team_id AND j.status = 'running'),
                            'completed', (SELECT count(*) FROM jobs j WHERE j.space_id = m.space_id AND j.team_id = m.team_id AND j.status = 'completed'),
                            'dead', (SELECT count(*) FROM jobs j WHERE j.space_id = m.space_id AND j.team_id = m.team_id AND j.status = 'dead')
                        ),
                        'active_leases', (
                            SELECT count(*) FROM jobs j
                            WHERE j.space_id = m.space_id AND j.team_id = m.team_id
                              AND j.status = 'running' AND j.lease_until > now()
                        ),
                        'proposals_total', (
                            SELECT count(*) FROM proposals p
                            WHERE p.space_id = m.space_id AND p.team_id = m.team_id
                        ),
                        'verification', jsonb_build_object(
                            'pending', (SELECT count(*) FROM verification_tasks vt WHERE vt.space_id = m.space_id AND vt.team_id = m.team_id AND vt.status = 'pending'),
                            'running', (SELECT count(*) FROM verification_tasks vt WHERE vt.space_id = m.space_id AND vt.team_id = m.team_id AND vt.status = 'running')
                        ),
                        'active_agents', (
                            SELECT count(DISTINCT p.actor_id) FROM proposals p
                            WHERE p.space_id = m.space_id AND p.team_id = m.team_id
                        ),
                        'latest_activity_at', (
                            SELECT max(ae.created_at) FROM audit_events ae
                            WHERE ae.space_id = m.space_id AND ae.team_id = m.team_id
                        )
                    )
                    ORDER BY s.created_at DESC, t.slug ASC
                ),
                '[]'::jsonb
            )
            FROM memberships m
            JOIN spaces s ON s.id = m.space_id
            JOIN teams t ON t.id = m.team_id
            LEFT JOIN release_heads rh ON rh.space_id = m.space_id
        $$
    """)

    op.execute("REVOKE ALL ON FUNCTION hub_team_agent_labels() FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION hub_team_agent_labels() TO {ROLE}")
    op.execute("REVOKE ALL ON FUNCTION hub_set_agent_label(uuid, text) FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION hub_set_agent_label(uuid, text) TO {ROLE}")
    op.execute("REVOKE ALL ON FUNCTION hub_global_overview() FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION hub_global_overview() TO {ROLE}")


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS hub_global_overview()")
    op.execute("DROP FUNCTION IF EXISTS hub_set_agent_label(uuid, text)")
    op.execute("DROP FUNCTION IF EXISTS hub_team_agent_labels()")
    op.drop_column("agent_credentials", "label")
