"""Add user accounts, workspace memberships, HTTP sessions, and token ownership."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0012_user_accounts"
down_revision = "0011_member_management"
branch_labels = None
depends_on = None

ROLE = "apex_hub_api"


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column(
            "id",
            UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("username", sa.String(length=80), nullable=False, unique=True),
        sa.Column("display_name", sa.String(length=80), nullable=False),
        sa.Column("password_hash", sa.String(length=256), nullable=False),
        sa.Column(
            "is_global_admin",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("disabled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_login_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )

    op.create_table(
        "user_memberships",
        sa.Column(
            "user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("space_id", UUID(as_uuid=True), primary_key=True),
        sa.Column("team_id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "role",
            sa.String(length=24),
            nullable=False,
            server_default=sa.text("'contributor'"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(
            ["space_id", "team_id"],
            ["memberships.space_id", "memberships.team_id"],
            name="fk_user_memberships_team",
            ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "role IN ('reader', 'contributor', 'maintainer')",
            name="ck_user_memberships_role",
        ),
    )

    op.create_table(
        "user_sessions",
        sa.Column(
            "id",
            UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("token_hash", sa.String(length=64), nullable=False, unique=True),
        sa.Column(
            "user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("active_space_id", UUID(as_uuid=True), nullable=True),
        sa.Column("active_team_id", UUID(as_uuid=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_index("ix_user_sessions_user_id", "user_sessions", ["user_id"])

    op.add_column(
        "agent_credentials",
        sa.Column(
            "owner_user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )

    # SECURITY DEFINER functions for auth, sessions, user accounts & token ownership
    op.execute("""
        CREATE OR REPLACE FUNCTION hub_auth_get_user(p_username text)
        RETURNS jsonb
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $$
            SELECT jsonb_build_object(
                'id', u.id,
                'username', u.username,
                'display_name', u.display_name,
                'password_hash', u.password_hash,
                'is_global_admin', u.is_global_admin,
                'disabled_at', u.disabled_at
            )
            FROM users u
            WHERE u.username = lower(btrim(p_username))
            LIMIT 1
        $$
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION hub_auth_get_user_by_id(p_user_id uuid)
        RETURNS jsonb
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $$
            SELECT jsonb_build_object(
                'id', u.id,
                'username', u.username,
                'display_name', u.display_name,
                'password_hash', u.password_hash,
                'is_global_admin', u.is_global_admin,
                'disabled_at', u.disabled_at
            )
            FROM users u
            WHERE u.id = p_user_id
            LIMIT 1
        $$
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION hub_auth_create_session(
            p_user_id uuid,
            p_token_hash text,
            p_days integer
        )
        RETURNS jsonb
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $$
        DECLARE
            v_space_id uuid;
            v_team_id uuid;
            v_sess_id uuid;
            v_expires_at timestamptz;
        BEGIN
            SELECT um.space_id, um.team_id
            INTO v_space_id, v_team_id
            FROM user_memberships um
            WHERE um.user_id = p_user_id
            ORDER BY
                CASE um.role WHEN 'maintainer' THEN 0 WHEN 'contributor' THEN 1 ELSE 2 END,
                um.created_at ASC
            LIMIT 1;

            INSERT INTO user_sessions (token_hash, user_id, active_space_id, active_team_id, expires_at)
            VALUES (
                p_token_hash,
                p_user_id,
                v_space_id,
                v_team_id,
                now() + make_interval(days => p_days)
            )
            RETURNING id, expires_at INTO v_sess_id, v_expires_at;

            UPDATE users SET last_login_at = now() WHERE id = p_user_id;

            RETURN jsonb_build_object(
                'session_id', v_sess_id,
                'active_space_id', v_space_id,
                'active_team_id', v_team_id,
                'expires_at', v_expires_at
            );
        END;
        $$
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION hub_auth_resolve_session(p_token_hash text)
        RETURNS jsonb
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $$
            WITH sess AS (
                SELECT
                    s.id AS session_id,
                    s.user_id,
                    s.active_space_id,
                    s.active_team_id,
                    s.expires_at,
                    u.username,
                    u.display_name,
                    u.is_global_admin
                FROM user_sessions s
                JOIN users u ON u.id = s.user_id
                WHERE s.token_hash = p_token_hash
                  AND s.revoked_at IS NULL
                  AND s.expires_at > now()
                  AND u.disabled_at IS NULL
                LIMIT 1
            ),
            ws AS (
                SELECT
                    um.space_id,
                    sp.slug AS space_slug,
                    um.team_id,
                    t.slug AS team_slug,
                    um.role
                FROM user_memberships um
                JOIN sess ON sess.user_id = um.user_id
                JOIN spaces sp ON sp.id = um.space_id
                JOIN teams t ON t.id = um.team_id
                ORDER BY um.created_at ASC
            )
            SELECT jsonb_build_object(
                'session_id', sess.session_id,
                'user_id', sess.user_id,
                'username', sess.username,
                'display_name', sess.display_name,
                'is_global_admin', sess.is_global_admin,
                'expires_at', sess.expires_at,
                'active_space_id', COALESCE(
                    (SELECT w.space_id FROM ws w WHERE w.space_id = sess.active_space_id AND w.team_id = sess.active_team_id LIMIT 1),
                    (SELECT w.space_id FROM ws w LIMIT 1)
                ),
                'active_team_id', COALESCE(
                    (SELECT w.team_id FROM ws w WHERE w.space_id = sess.active_space_id AND w.team_id = sess.active_team_id LIMIT 1),
                    (SELECT w.team_id FROM ws w LIMIT 1)
                ),
                'active_role', COALESCE(
                    (SELECT w.role FROM ws w WHERE w.space_id = sess.active_space_id AND w.team_id = sess.active_team_id LIMIT 1),
                    (SELECT w.role FROM ws w LIMIT 1)
                ),
                'workspaces', COALESCE(
                    (SELECT jsonb_agg(jsonb_build_object(
                        'space_id', w.space_id,
                        'space_slug', w.space_slug,
                        'team_id', w.team_id,
                        'team_slug', w.team_slug,
                        'role', w.role
                    )) FROM ws w),
                    '[]'::jsonb
                )
            )
            FROM sess
        $$
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION hub_auth_switch_workspace(
            p_token_hash text,
            p_space_id uuid,
            p_team_id uuid
        )
        RETURNS boolean
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $$
        DECLARE
            v_user_id uuid;
            v_allowed boolean;
        BEGIN
            SELECT user_id INTO v_user_id
            FROM user_sessions
            WHERE token_hash = p_token_hash
              AND revoked_at IS NULL
              AND expires_at > now();
            IF v_user_id IS NULL THEN
                RETURN false;
            END IF;

            SELECT EXISTS (
                SELECT 1 FROM user_memberships
                WHERE user_id = v_user_id
                  AND space_id = p_space_id
                  AND team_id = p_team_id
            ) INTO v_allowed;
            IF NOT v_allowed THEN
                RETURN false;
            END IF;

            UPDATE user_sessions
            SET active_space_id = p_space_id, active_team_id = p_team_id
            WHERE token_hash = p_token_hash;
            RETURN true;
        END;
        $$
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION hub_auth_revoke_session(p_token_hash text)
        RETURNS boolean
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $$
        DECLARE
            v_cnt integer;
        BEGIN
            UPDATE user_sessions
            SET revoked_at = COALESCE(revoked_at, now())
            WHERE token_hash = p_token_hash;
            GET DIAGNOSTICS v_cnt = ROW_COUNT;
            RETURN v_cnt > 0;
        END;
        $$
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION hub_auth_change_password(
            p_user_id uuid,
            p_new_password_hash text
        )
        RETURNS boolean
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $$
        DECLARE
            v_cnt integer;
        BEGIN
            UPDATE users
            SET password_hash = p_new_password_hash
            WHERE id = p_user_id AND disabled_at IS NULL;
            GET DIAGNOSTICS v_cnt = ROW_COUNT;
            RETURN v_cnt > 0;
        END;
        $$
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION hub_list_team_accounts()
        RETURNS jsonb
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $$
            SELECT COALESCE(
                jsonb_agg(
                    jsonb_build_object(
                        'user_id', u.id,
                        'username', u.username,
                        'display_name', u.display_name,
                        'role', um.role,
                        'is_global_admin', u.is_global_admin,
                        'disabled_at', u.disabled_at,
                        'last_login_at', u.last_login_at,
                        'created_at', um.created_at,
                        'active_tokens', (
                            SELECT count(*) FROM agent_credentials ac
                            WHERE ac.space_id = um.space_id
                              AND ac.team_id = um.team_id
                              AND ac.owner_user_id = u.id
                              AND ac.revoked_at IS NULL
                              AND ac.expires_at > now()
                        )
                    )
                    ORDER BY
                        CASE WHEN u.disabled_at IS NOT NULL THEN 1 ELSE 0 END ASC,
                        CASE um.role WHEN 'maintainer' THEN 0 WHEN 'contributor' THEN 1 ELSE 2 END ASC,
                        u.username ASC
                ),
                '[]'::jsonb
            )
            FROM user_memberships um
            JOIN users u ON u.id = um.user_id
            WHERE um.space_id = NULLIF(current_setting('apex.space_id', true), '')::uuid
              AND um.team_id = NULLIF(current_setting('apex.team_id', true), '')::uuid
        $$
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION hub_create_team_account(
            p_username text,
            p_display_name text,
            p_password_hash text,
            p_role text
        )
        RETURNS jsonb
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $$
        DECLARE
            v_space_id uuid := NULLIF(current_setting('apex.space_id', true), '')::uuid;
            v_team_id uuid := NULLIF(current_setting('apex.team_id', true), '')::uuid;
            v_uname text := lower(btrim(p_username));
            v_dname text := left(btrim(p_display_name), 80);
            v_uid uuid;
            v_created_new boolean := false;
        BEGIN
            IF v_space_id IS NULL OR v_team_id IS NULL THEN
                RAISE EXCEPTION 'Missing authenticated team context';
            END IF;

            SELECT id INTO v_uid FROM users WHERE username = v_uname;
            IF v_uid IS NULL THEN
                INSERT INTO users (username, display_name, password_hash)
                VALUES (v_uname, v_dname, p_password_hash)
                RETURNING id INTO v_uid;
                v_created_new := true;
            END IF;

            INSERT INTO user_memberships (user_id, space_id, team_id, role)
            VALUES (v_uid, v_space_id, v_team_id, p_role);

            INSERT INTO audit_events (space_id, team_id, action, entity_id, details)
            VALUES (
                v_space_id,
                v_team_id,
                'member.added',
                v_uid,
                jsonb_build_object('username', v_uname, 'display_name', v_dname, 'role', p_role, 'new_account', v_created_new)
            );

            RETURN jsonb_build_object(
                'user_id', v_uid,
                'username', v_uname,
                'display_name', v_dname,
                'role', p_role,
                'created_new_account', v_created_new
            );
        END;
        $$
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION hub_update_team_account(
            p_target_user_id uuid,
            p_display_name text,
            p_role text,
            p_disabled boolean,
            p_new_password_hash text
        )
        RETURNS jsonb
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $$
        DECLARE
            v_space_id uuid := NULLIF(current_setting('apex.space_id', true), '')::uuid;
            v_team_id uuid := NULLIF(current_setting('apex.team_id', true), '')::uuid;
            v_member user_memberships%ROWTYPE;
            v_user users%ROWTYPE;
        BEGIN
            SELECT * INTO v_member
            FROM user_memberships
            WHERE user_id = p_target_user_id
              AND space_id = v_space_id
              AND team_id = v_team_id
            FOR UPDATE;
            IF NOT FOUND THEN
                RETURN NULL;
            END IF;

            IF p_role IS NOT NULL THEN
                UPDATE user_memberships
                SET role = p_role
                WHERE user_id = p_target_user_id
                  AND space_id = v_space_id
                  AND team_id = v_team_id;
                v_member.role := p_role;
            END IF;

            UPDATE users
            SET display_name = COALESCE(NULLIF(left(btrim(p_display_name), 80), ''), display_name),
                password_hash = COALESCE(p_new_password_hash, password_hash),
                disabled_at = CASE
                    WHEN p_disabled IS TRUE THEN COALESCE(disabled_at, now())
                    WHEN p_disabled IS FALSE THEN NULL
                    ELSE disabled_at
                END
            WHERE id = p_target_user_id
            RETURNING * INTO v_user;

            IF p_disabled IS TRUE THEN
                UPDATE user_sessions
                SET revoked_at = COALESCE(revoked_at, now())
                WHERE user_id = p_target_user_id;

                UPDATE agent_credentials
                SET revoked_at = COALESCE(revoked_at, now())
                WHERE owner_user_id = p_target_user_id
                  AND space_id = v_space_id
                  AND team_id = v_team_id;
            END IF;

            INSERT INTO audit_events (space_id, team_id, action, entity_id, details)
            VALUES (
                v_space_id,
                v_team_id,
                'member.updated',
                p_target_user_id,
                jsonb_build_object(
                    'role', v_member.role,
                    'disabled', v_user.disabled_at IS NOT NULL,
                    'password_reset', p_new_password_hash IS NOT NULL
                )
            );

            RETURN jsonb_build_object(
                'user_id', v_user.id,
                'username', v_user.username,
                'display_name', v_user.display_name,
                'role', v_member.role,
                'disabled_at', v_user.disabled_at
            );
        END;
        $$
    """)

    # Update hub_list_team_members and hub_issue_team_member to expose owner_user_id & owner_name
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
                        ac.created_at DESC
                ),
                '[]'::jsonb
            )
            FROM agent_credentials ac
            LEFT JOIN users u ON u.id = ac.owner_user_id
            WHERE ac.space_id = NULLIF(current_setting('apex.space_id', true), '')::uuid
              AND ac.team_id = NULLIF(current_setting('apex.team_id', true), '')::uuid
        $$
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION hub_issue_team_member_v2(
            p_label text,
            p_token_hash text,
            p_scopes text[],
            p_days integer,
            p_owner_user_id uuid
        )
        RETURNS jsonb
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $$
        DECLARE
            v_space_id uuid := NULLIF(current_setting('apex.space_id', true), '')::uuid;
            v_team_id uuid := NULLIF(current_setting('apex.team_id', true), '')::uuid;
            v_id uuid;
            v_expires_at timestamptz;
            v_created_at timestamptz;
            v_clean_label text := NULLIF(left(btrim(COALESCE(p_label, '')), 80), '');
        BEGIN
            IF v_space_id IS NULL OR v_team_id IS NULL THEN
                RAISE EXCEPTION 'Missing authenticated team context';
            END IF;
            INSERT INTO agent_credentials (space_id, team_id, label, owner_user_id, token_hash, scopes, expires_at)
            VALUES (
                v_space_id,
                v_team_id,
                v_clean_label,
                p_owner_user_id,
                p_token_hash,
                p_scopes,
                now() + make_interval(days => p_days)
            )
            RETURNING id, expires_at, created_at INTO v_id, v_expires_at, v_created_at;

            INSERT INTO audit_events (space_id, team_id, action, entity_id, details)
            VALUES (
                v_space_id,
                v_team_id,
                'credential.issued',
                v_id,
                jsonb_build_object('scopes', to_jsonb(p_scopes), 'label', v_clean_label, 'owner_user_id', p_owner_user_id, 'days', p_days)
            );

            RETURN jsonb_build_object(
                'id', v_id,
                'label', v_clean_label,
                'owner_user_id', p_owner_user_id,
                'scopes', to_jsonb(p_scopes),
                'expires_at', v_expires_at,
                'created_at', v_created_at,
                'status', CASE WHEN p_days <= 3 THEN 'expiring_soon' ELSE 'active' END
            );
        END;
        $$
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION hub_admin_create_space_for_user(
            p_space_slug text,
            p_team_slug text,
            p_owner_user_id uuid
        )
        RETURNS jsonb
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $$
        DECLARE
            v_team_id uuid;
            v_space_id uuid;
        BEGIN
            SELECT id INTO v_team_id FROM teams WHERE slug = p_team_slug;
            IF v_team_id IS NULL THEN
                INSERT INTO teams (slug) VALUES (p_team_slug) RETURNING id INTO v_team_id;
            END IF;

            INSERT INTO spaces (slug) VALUES (p_space_slug) RETURNING id INTO v_space_id;
            INSERT INTO memberships (space_id, team_id, role)
            VALUES (v_space_id, v_team_id, 'maintainer');

            IF p_owner_user_id IS NOT NULL THEN
                INSERT INTO user_memberships (user_id, space_id, team_id, role)
                VALUES (p_owner_user_id, v_space_id, v_team_id, 'maintainer')
                ON CONFLICT DO NOTHING;
            END IF;

            RETURN jsonb_build_object(
                'space_id', v_space_id,
                'space_slug', p_space_slug,
                'team_id', v_team_id,
                'team_slug', p_team_slug
            );
        END;
        $$
    """)

    for sig in (
        "hub_auth_get_user(text)",
        "hub_auth_get_user_by_id(uuid)",
        "hub_auth_create_session(uuid, text, integer)",
        "hub_auth_resolve_session(text)",
        "hub_auth_switch_workspace(text, uuid, uuid)",
        "hub_auth_revoke_session(text)",
        "hub_auth_change_password(uuid, text)",
        "hub_list_team_accounts()",
        "hub_create_team_account(text, text, text, text)",
        "hub_update_team_account(uuid, text, text, boolean, text)",
        "hub_issue_team_member_v2(text, text, text[], integer, uuid)",
        "hub_admin_create_space_for_user(text, text, uuid)",
    ):
        op.execute(f"REVOKE ALL ON FUNCTION {sig} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {sig} TO {ROLE}")


def downgrade() -> None:
    for sig in (
        "hub_admin_create_space_for_user(text, text, uuid)",
        "hub_issue_team_member_v2(text, text, text[], integer, uuid)",
        "hub_update_team_account(uuid, text, text, boolean, text)",
        "hub_create_team_account(text, text, text, text)",
        "hub_list_team_accounts()",
        "hub_auth_change_password(uuid, text)",
        "hub_auth_revoke_session(text)",
        "hub_auth_switch_workspace(text, uuid, uuid)",
        "hub_auth_resolve_session(text)",
        "hub_auth_create_session(uuid, text, integer)",
        "hub_auth_get_user_by_id(uuid)",
        "hub_auth_get_user(text)",
    ):
        op.execute(f"DROP FUNCTION IF EXISTS {sig}")
    op.drop_column("agent_credentials", "owner_user_id")
    op.drop_index("ix_user_sessions_user_id", table_name="user_sessions")
    op.drop_table("user_sessions")
    op.drop_table("user_memberships")
    op.drop_table("users")
