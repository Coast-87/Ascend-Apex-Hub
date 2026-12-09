"""Add live connection tracking for tokens/sessions and RLS grants for one-click maintainer approval."""

import sqlalchemy as sa
from alembic import op

revision = "0013_connection_tracking"
down_revision = "0012_user_accounts"
branch_labels = None
depends_on = None

ROLE = "apex_hub_api"


def upgrade() -> None:
    # 1. Track live connections on agent_credentials & user_sessions
    op.add_column(
        "agent_credentials",
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "agent_credentials",
        sa.Column("last_client_ip", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "agent_credentials",
        sa.Column("last_user_agent", sa.String(length=200), nullable=True),
    )
    op.add_column(
        "agent_credentials",
        sa.Column("last_endpoint", sa.String(length=120), nullable=True),
    )
    op.add_column(
        "agent_credentials",
        sa.Column(
            "request_count",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )

    op.add_column(
        "user_sessions",
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "user_sessions",
        sa.Column("last_client_ip", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "user_sessions",
        sa.Column("last_user_agent", sa.String(length=200), nullable=True),
    )

    # 2. Allow apex_hub_api to read proposal_evidence and publish knowledge_revisions/revision_evidence under strict RLS
    space = "NULLIF(current_setting('apex.space_id', true), '')::uuid"
    team = "NULLIF(current_setting('apex.team_id', true), '')::uuid"
    team_pred = f"space_id = {space} AND team_id = {team}"

    op.execute(f"GRANT SELECT ON TABLE proposal_evidence TO {ROLE}")
    op.execute(
        f"CREATE POLICY apex_runtime_pe_select ON proposal_evidence FOR SELECT TO {ROLE} USING ({team_pred})"
    )

    for table in ("knowledge_revisions", "revision_evidence"):
        op.execute(f"GRANT INSERT ON TABLE {table} TO {ROLE}")
        op.execute(
            f"CREATE POLICY apex_runtime_space_insert ON {table} FOR INSERT TO {ROLE} WITH CHECK (space_id = {space})"
        )

    # 3. SECURITY DEFINER functions for heartbeat touches and live connection listing
    op.execute("""
        CREATE OR REPLACE FUNCTION hub_touch_agent_connection(
            p_credential_id uuid,
            p_ip text,
            p_ua text,
            p_endpoint text
        )
        RETURNS void
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $$
            UPDATE agent_credentials
            SET last_used_at = now(),
                last_client_ip = NULLIF(left(btrim(COALESCE(p_ip, '')), 64), ''),
                last_user_agent = NULLIF(left(btrim(COALESCE(p_ua, '')), 200), ''),
                last_endpoint = NULLIF(left(btrim(COALESCE(p_endpoint, '')), 120), ''),
                request_count = request_count + 1
            WHERE id = p_credential_id
              AND revoked_at IS NULL
        $$
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION hub_touch_session_connection(
            p_session_id uuid,
            p_ip text,
            p_ua text
        )
        RETURNS void
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $$
            UPDATE user_sessions
            SET last_seen_at = now(),
                last_client_ip = NULLIF(left(btrim(COALESCE(p_ip, '')), 64), ''),
                last_user_agent = NULLIF(left(btrim(COALESCE(p_ua, '')), 200), '')
            WHERE id = p_session_id
              AND revoked_at IS NULL
        $$
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION hub_list_active_connections()
        RETURNS jsonb
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $$
            WITH ctx AS (
                SELECT
                    NULLIF(current_setting('apex.space_id', true), '')::uuid AS space_id,
                    NULLIF(current_setting('apex.team_id', true), '')::uuid AS team_id
            ),
            token_rows AS (
                SELECT
                    jsonb_build_object(
                        'kind', 'token',
                        'id', ac.id,
                        'label', COALESCE(ac.label, '未命名 Token'),
                        'owner_name', u.display_name,
                        'owner_username', u.username,
                        'scopes', to_jsonb(ac.scopes),
                        'status', CASE
                            WHEN ac.revoked_at IS NOT NULL THEN 'revoked'
                            WHEN ac.expires_at <= now() THEN 'expired'
                            WHEN ac.expires_at <= now() + interval '72 hours' THEN 'expiring_soon'
                            ELSE 'active'
                        END,
                        'online_state', CASE
                            WHEN ac.last_used_at IS NOT NULL AND ac.last_used_at >= now() - interval '5 minutes' THEN 'online'
                            WHEN ac.last_used_at IS NOT NULL AND ac.last_used_at >= now() - interval '60 minutes' THEN 'recent'
                            WHEN ac.last_used_at IS NOT NULL THEN 'offline'
                            ELSE 'never'
                        END,
                        'last_seen_at', ac.last_used_at,
                        'client_ip', ac.last_client_ip,
                        'user_agent', ac.last_user_agent,
                        'last_endpoint', ac.last_endpoint,
                        'request_count', ac.request_count,
                        'expires_at', ac.expires_at,
                        'created_at', ac.created_at
                    ) AS item,
                    CASE
                        WHEN ac.last_used_at IS NOT NULL AND ac.last_used_at >= now() - interval '5 minutes' THEN 0
                        WHEN ac.last_used_at IS NOT NULL AND ac.last_used_at >= now() - interval '60 minutes' THEN 1
                        WHEN ac.last_used_at IS NOT NULL THEN 2
                        ELSE 3
                    END AS rank_order,
                    COALESCE(ac.last_used_at, ac.created_at) AS sort_ts
                FROM agent_credentials ac
                JOIN ctx ON ac.space_id = ctx.space_id AND ac.team_id = ctx.team_id
                LEFT JOIN users u ON u.id = ac.owner_user_id
                WHERE ac.revoked_at IS NULL AND ac.expires_at > now()
            ),
            web_rows AS (
                SELECT DISTINCT ON (u.id)
                    jsonb_build_object(
                        'kind', 'web',
                        'id', s.id,
                        'user_id', u.id,
                        'label', u.display_name,
                        'owner_name', u.display_name,
                        'owner_username', u.username,
                        'role', um.role,
                        'online_state', CASE
                            WHEN COALESCE(s.last_seen_at, s.created_at) >= now() - interval '5 minutes' THEN 'online'
                            WHEN COALESCE(s.last_seen_at, s.created_at) >= now() - interval '60 minutes' THEN 'recent'
                            ELSE 'offline'
                        END,
                        'last_seen_at', COALESCE(s.last_seen_at, s.created_at),
                        'client_ip', s.last_client_ip,
                        'user_agent', s.last_user_agent,
                        'last_endpoint', '网页控制台',
                        'request_count', NULL,
                        'expires_at', s.expires_at,
                        'created_at', s.created_at
                    ) AS item,
                    CASE
                        WHEN COALESCE(s.last_seen_at, s.created_at) >= now() - interval '5 minutes' THEN 0
                        WHEN COALESCE(s.last_seen_at, s.created_at) >= now() - interval '60 minutes' THEN 1
                        ELSE 2
                    END AS rank_order,
                    COALESCE(s.last_seen_at, s.created_at) AS sort_ts
                FROM user_sessions s
                JOIN users u ON u.id = s.user_id AND u.disabled_at IS NULL
                JOIN ctx ON s.active_space_id = ctx.space_id AND s.active_team_id = ctx.team_id
                JOIN user_memberships um
                  ON um.user_id = u.id
                 AND um.space_id = ctx.space_id
                 AND um.team_id = ctx.team_id
                WHERE s.revoked_at IS NULL AND s.expires_at > now()
                ORDER BY u.id, COALESCE(s.last_seen_at, s.created_at) DESC
            ),
            combined AS (
                SELECT item, rank_order, sort_ts FROM token_rows
                UNION ALL
                SELECT item, rank_order, sort_ts FROM web_rows
            )
            SELECT COALESCE(
                jsonb_agg(item ORDER BY rank_order ASC, sort_ts DESC),
                '[]'::jsonb
            )
            FROM combined
        $$
    """)

    # 4. Enrich hub_list_team_members with real-time last_used_at, IP, UA, request_count & online_state
    op.execute("""
        CREATE OR REPLACE FUNCTION hub_list_team_members()
        RETURNS jsonb
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $$
            SELECT COALESCE(
                jsonb_agg(
                    jsonb_build_object(
                        'id', ac.id,
                        'label', ac.label,
                        'owner_user_id', ac.owner_user_id,
                        'owner_name', u.display_name,
                        'owner_username', u.username,
                        'scopes', to_jsonb(ac.scopes),
                        'expires_at', ac.expires_at,
                        'revoked_at', ac.revoked_at,
                        'created_at', ac.created_at,
                        'last_used_at', ac.last_used_at,
                        'last_client_ip', ac.last_client_ip,
                        'last_user_agent', ac.last_user_agent,
                        'last_endpoint', ac.last_endpoint,
                        'request_count', ac.request_count,
                        'online_state', CASE
                            WHEN ac.revoked_at IS NOT NULL OR ac.expires_at <= now() THEN 'offline'
                            WHEN ac.last_used_at IS NOT NULL AND ac.last_used_at >= now() - interval '5 minutes' THEN 'online'
                            WHEN ac.last_used_at IS NOT NULL AND ac.last_used_at >= now() - interval '60 minutes' THEN 'recent'
                            WHEN ac.last_used_at IS NOT NULL THEN 'offline'
                            ELSE 'never'
                        END,
                        'status', CASE
                            WHEN ac.revoked_at IS NOT NULL THEN 'revoked'
                            WHEN ac.expires_at <= now() THEN 'expired'
                            WHEN ac.expires_at <= now() + interval '72 hours' THEN 'expiring_soon'
                            ELSE 'active'
                        END,
                        'proposals_count', (
                            SELECT count(*) FROM proposals p
                            WHERE p.space_id = ac.space_id
                              AND p.team_id = ac.team_id
                              AND p.actor_id = ac.id
                        ),
                        'evidence_count', (
                            SELECT count(*) FROM evidence e
                            WHERE e.space_id = ac.space_id
                              AND e.team_id = ac.team_id
                              AND e.actor_id = ac.id
                        ),
                        'last_active_at', (
                            SELECT max(ts) FROM (
                                SELECT ac.last_used_at AS ts
                                UNION ALL
                                SELECT max(p.created_at) AS ts FROM proposals p
                                WHERE p.space_id = ac.space_id AND p.team_id = ac.team_id AND p.actor_id = ac.id
                                UNION ALL
                                SELECT max(e.created_at) AS ts FROM evidence e
                                WHERE e.space_id = ac.space_id AND e.team_id = ac.team_id AND e.actor_id = ac.id
                                UNION ALL
                                SELECT max(ae.created_at) AS ts FROM audit_events ae
                                WHERE ae.space_id = ac.space_id AND ae.team_id = ac.team_id AND ae.entity_id = ac.id
                            ) t
                        )
                    )
                    ORDER BY
                        CASE
                            WHEN ac.revoked_at IS NOT NULL THEN 2
                            WHEN ac.expires_at <= now() THEN 1
                            ELSE 0
                        END ASC,
                        COALESCE(ac.last_used_at, ac.created_at) DESC
                ),
                '[]'::jsonb
            )
            FROM agent_credentials ac
            LEFT JOIN users u ON u.id = ac.owner_user_id
            WHERE ac.space_id = NULLIF(current_setting('apex.space_id', true), '')::uuid
              AND ac.team_id = NULLIF(current_setting('apex.team_id', true), '')::uuid
        $$
    """)

    for sig in (
        "hub_touch_agent_connection(uuid, text, text, text)",
        "hub_touch_session_connection(uuid, text, text)",
        "hub_list_active_connections()",
    ):
        op.execute(f"REVOKE ALL ON FUNCTION {sig} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {sig} TO {ROLE}")


def downgrade() -> None:
    for sig in (
        "hub_list_active_connections()",
        "hub_touch_session_connection(uuid, text, text)",
        "hub_touch_agent_connection(uuid, text, text, text)",
    ):
        op.execute(f"DROP FUNCTION IF EXISTS {sig}")

    for table in ("knowledge_revisions", "revision_evidence"):
        op.execute(f"DROP POLICY IF EXISTS apex_runtime_space_insert ON {table}")
        op.execute(f"REVOKE INSERT ON TABLE {table} FROM {ROLE}")

    op.execute("DROP POLICY IF EXISTS apex_runtime_pe_select ON proposal_evidence")
    op.execute(f"REVOKE SELECT ON TABLE proposal_evidence FROM {ROLE}")

    op.drop_column("user_sessions", "last_user_agent")
    op.drop_column("user_sessions", "last_client_ip")
    op.drop_column("user_sessions", "last_seen_at")

    op.drop_column("agent_credentials", "request_count")
    op.drop_column("agent_credentials", "last_endpoint")
    op.drop_column("agent_credentials", "last_user_agent")
    op.drop_column("agent_credentials", "last_client_ip")
    op.drop_column("agent_credentials", "last_used_at")
