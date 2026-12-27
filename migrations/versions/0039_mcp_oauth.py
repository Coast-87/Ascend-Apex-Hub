"""MCP-only OAuth clients, consent grants and single-use credentials."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "0039_mcp_oauth"
down_revision = "0038_worker_probe_protocol_grants"


def upgrade() -> None:
    op.create_table(
        "mcp_oauth_clients",
        sa.Column("id", sa.String(48), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("redirect_uris", ARRAY(sa.String(512)), nullable=False),
        sa.Column("auth_method", sa.String(24), nullable=False),
        sa.Column("secret_hash", sa.String(64)),
        sa.Column("allow_refresh", sa.Boolean(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_table(
        "mcp_oauth_grants",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "client_id",
            sa.String(48),
            sa.ForeignKey("mcp_oauth_clients.id"),
            nullable=False,
        ),
        sa.Column("space_id", sa.Uuid(), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.Column("agent_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["space_id", "team_id", "agent_id"],
            [
                "agent_credentials.space_id",
                "agent_credentials.team_id",
                "agent_credentials.id",
            ],
            ondelete="CASCADE",
        ),
        sa.Column(
            "user_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("scopes", ARRAY(sa.String(48)), nullable=False),
        sa.Column("resource", sa.String(512), nullable=False),
        sa.Column("redirect_uri", sa.String(512), nullable=False),
        sa.Column("challenge", sa.String(43), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
    )
    op.create_table(
        "mcp_oauth_tokens",
        sa.Column("digest", sa.String(64), primary_key=True),
        sa.Column(
            "grant_id",
            sa.Uuid(),
            sa.ForeignKey("mcp_oauth_grants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "kind IN ('code','access','refresh')", name="ck_mcp_oauth_token_kind"
        ),
    )
    op.create_index("ix_mcp_oauth_tokens_grant_id", "mcp_oauth_tokens", ["grant_id"])

    for table in ("mcp_oauth_clients", "mcp_oauth_grants", "mcp_oauth_tokens"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"GRANT SELECT, INSERT ON {table} TO apex_hub_api")
    op.execute("""
        CREATE POLICY oauth_client ON mcp_oauth_clients TO apex_hub_api
        USING (id = current_setting('apex.oauth_client', true))
    """)
    op.execute("""
        CREATE POLICY oauth_token ON mcp_oauth_tokens TO apex_hub_api
        USING (digest = current_setting('apex.oauth_digest', true))
        WITH CHECK (grant_id = NULLIF(current_setting('apex.oauth_grant', true), '')::uuid)
    """)
    op.execute("""
        CREATE POLICY oauth_grant ON mcp_oauth_grants TO apex_hub_api
        USING (id IN (SELECT grant_id FROM mcp_oauth_tokens))
        WITH CHECK (id = NULLIF(current_setting('apex.oauth_grant', true), '')::uuid)
    """)
    op.execute("GRANT UPDATE (consumed_at) ON mcp_oauth_tokens TO apex_hub_api")
    op.execute("GRANT UPDATE (revoked_at) ON mcp_oauth_grants TO apex_hub_api")

    # The API cannot enumerate users, memberships, or agent credentials. Consent
    # sees only the signed-in member's own agents. A token sees only its grant.
    op.execute("""
        CREATE FUNCTION hub_mcp_oauth_agents(p_session_hash text)
        RETURNS TABLE (agent_id uuid, user_id uuid, space_id uuid, team_id uuid,
                       label text, scopes text[], member_role text, expires_at timestamptz)
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
            WITH subject AS (
                SELECT (s->>'user_id')::uuid AS uid, (s->>'active_space_id')::uuid AS sid,
                       (s->>'active_team_id')::uuid AS tid, NULL::uuid AS aid
                FROM hub_auth_resolve_session(p_session_hash) AS s
                WHERE p_session_hash IS NOT NULL
                UNION ALL
                SELECT g.user_id, g.space_id, g.team_id, g.agent_id
                FROM mcp_oauth_tokens t
                JOIN mcp_oauth_grants g ON g.id = t.grant_id
                WHERE p_session_hash IS NULL AND t.digest = current_setting('apex.oauth_digest', true)
                  AND t.expires_at > now() AND t.consumed_at IS NULL
                  AND g.revoked_at IS NULL AND g.expires_at > now()
            )
            SELECT a.id, u.id, a.space_id, a.team_id, a.label::text, a.scopes::text[], m.role::text, a.expires_at
            FROM subject s
            JOIN users u ON u.id = s.uid AND u.disabled_at IS NULL
            JOIN user_memberships m ON (m.user_id, m.space_id, m.team_id) = (s.uid, s.sid, s.tid)
            JOIN agent_credentials a ON (a.owner_user_id, a.space_id, a.team_id) = (s.uid, s.sid, s.tid)
            WHERE (s.aid IS NULL OR a.id = s.aid) AND a.revoked_at IS NULL AND a.expires_at > now()
            ORDER BY a.created_at DESC
        $$
    """)
    op.execute("REVOKE ALL ON FUNCTION hub_mcp_oauth_agents(text) FROM PUBLIC")
    op.execute("GRANT EXECUTE ON FUNCTION hub_mcp_oauth_agents(text) TO apex_hub_api")


def downgrade() -> None:
    op.execute("DROP FUNCTION hub_mcp_oauth_agents(text)")
    op.execute("DROP POLICY oauth_grant ON mcp_oauth_grants")
    op.drop_table("mcp_oauth_tokens")
    op.drop_table("mcp_oauth_grants")
    op.drop_table("mcp_oauth_clients")
