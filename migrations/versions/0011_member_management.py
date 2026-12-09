"""Add RLS-safe member credential lifecycle functions for web management."""

from alembic import op

revision = "0011_member_management"
down_revision = "0010_release_files_quickref"
branch_labels = None
depends_on = None

ROLE = "apex_hub_api"


def upgrade() -> None:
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
            WHERE ac.space_id = NULLIF(current_setting('apex.space_id', true), '')::uuid
              AND ac.team_id = NULLIF(current_setting('apex.team_id', true), '')::uuid
        $$
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION hub_issue_team_member(
            p_label text,
            p_token_hash text,
            p_scopes text[],
            p_days integer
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
            INSERT INTO agent_credentials (space_id, team_id, label, token_hash, scopes, expires_at)
            VALUES (
                v_space_id,
                v_team_id,
                v_clean_label,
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
                jsonb_build_object('scopes', to_jsonb(p_scopes), 'label', v_clean_label, 'days', p_days)
            );

            RETURN jsonb_build_object(
                'id', v_id,
                'label', v_clean_label,
                'scopes', to_jsonb(p_scopes),
                'expires_at', v_expires_at,
                'created_at', v_created_at,
                'status', CASE WHEN p_days <= 3 THEN 'expiring_soon' ELSE 'active' END
            );
        END;
        $$
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION hub_update_team_member(
            p_member_id uuid,
            p_label text,
            p_scopes text[]
        )
        RETURNS jsonb
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $$
        DECLARE
            v_space_id uuid := NULLIF(current_setting('apex.space_id', true), '')::uuid;
            v_team_id uuid := NULLIF(current_setting('apex.team_id', true), '')::uuid;
            v_row agent_credentials%ROWTYPE;
            v_clean_label text;
        BEGIN
            SELECT * INTO v_row
            FROM agent_credentials
            WHERE id = p_member_id
              AND space_id = v_space_id
              AND team_id = v_team_id
            FOR UPDATE;
            IF NOT FOUND THEN
                RETURN NULL;
            END IF;

            v_clean_label := CASE
                WHEN p_label IS NULL THEN v_row.label
                ELSE NULLIF(left(btrim(p_label), 80), '')
            END;

            UPDATE agent_credentials
            SET label = v_clean_label,
                scopes = COALESCE(p_scopes, v_row.scopes)
            WHERE id = p_member_id
              AND space_id = v_space_id
              AND team_id = v_team_id
            RETURNING * INTO v_row;

            INSERT INTO audit_events (space_id, team_id, action, entity_id, details)
            VALUES (
                v_space_id,
                v_team_id,
                'credential.updated',
                p_member_id,
                jsonb_build_object('label', v_row.label, 'scopes', to_jsonb(v_row.scopes))
            );

            RETURN jsonb_build_object(
                'id', v_row.id,
                'label', v_row.label,
                'scopes', to_jsonb(v_row.scopes),
                'expires_at', v_row.expires_at,
                'revoked_at', v_row.revoked_at,
                'created_at', v_row.created_at
            );
        END;
        $$
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION hub_revoke_team_member(p_member_id uuid)
        RETURNS boolean
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $$
        DECLARE
            v_space_id uuid := NULLIF(current_setting('apex.space_id', true), '')::uuid;
            v_team_id uuid := NULLIF(current_setting('apex.team_id', true), '')::uuid;
            v_updated integer;
        BEGIN
            UPDATE agent_credentials
            SET revoked_at = COALESCE(revoked_at, now())
            WHERE id = p_member_id
              AND space_id = v_space_id
              AND team_id = v_team_id;
            GET DIAGNOSTICS v_updated = ROW_COUNT;
            IF v_updated > 0 THEN
                INSERT INTO audit_events (space_id, team_id, action, entity_id, details)
                VALUES (v_space_id, v_team_id, 'credential.revoked', p_member_id, '{}'::jsonb);
                RETURN true;
            END IF;
            RETURN false;
        END;
        $$
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION hub_rotate_team_member(
            p_member_id uuid,
            p_new_token_hash text,
            p_days integer
        )
        RETURNS jsonb
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $$
        DECLARE
            v_space_id uuid := NULLIF(current_setting('apex.space_id', true), '')::uuid;
            v_team_id uuid := NULLIF(current_setting('apex.team_id', true), '')::uuid;
            v_old agent_credentials%ROWTYPE;
            v_new_id uuid;
            v_expires_at timestamptz;
            v_created_at timestamptz;
        BEGIN
            SELECT * INTO v_old
            FROM agent_credentials
            WHERE id = p_member_id
              AND space_id = v_space_id
              AND team_id = v_team_id
            FOR UPDATE;
            IF NOT FOUND THEN
                RETURN NULL;
            END IF;

            INSERT INTO agent_credentials (space_id, team_id, label, token_hash, scopes, expires_at)
            VALUES (
                v_space_id,
                v_team_id,
                v_old.label,
                p_new_token_hash,
                v_old.scopes,
                now() + make_interval(days => p_days)
            )
            RETURNING id, expires_at, created_at INTO v_new_id, v_expires_at, v_created_at;

            UPDATE agent_credentials
            SET revoked_at = COALESCE(revoked_at, now())
            WHERE id = p_member_id;

            INSERT INTO audit_events (space_id, team_id, action, entity_id, details)
            VALUES (
                v_space_id,
                v_team_id,
                'credential.rotated',
                v_new_id,
                jsonb_build_object('replaced_id', p_member_id, 'label', v_old.label, 'days', p_days)
            );

            RETURN jsonb_build_object(
                'id', v_new_id,
                'replaced_id', p_member_id,
                'label', v_old.label,
                'scopes', to_jsonb(v_old.scopes),
                'expires_at', v_expires_at,
                'created_at', v_created_at
            );
        END;
        $$
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION hub_admin_create_space_with_token(
            p_space_slug text,
            p_team_slug text,
            p_label text,
            p_token_hash text,
            p_scopes text[],
            p_days integer
        )
        RETURNS jsonb
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $$
        DECLARE
            v_team_id uuid;
            v_space_id uuid;
            v_cred_id uuid;
            v_expires_at timestamptz;
            v_clean_label text := NULLIF(left(btrim(COALESCE(p_label, '')), 80), '');
        BEGIN
            SELECT id INTO v_team_id FROM teams WHERE slug = p_team_slug;
            IF v_team_id IS NULL THEN
                INSERT INTO teams (slug) VALUES (p_team_slug) RETURNING id INTO v_team_id;
            END IF;

            INSERT INTO spaces (slug) VALUES (p_space_slug) RETURNING id INTO v_space_id;
            INSERT INTO memberships (space_id, team_id, role)
            VALUES (v_space_id, v_team_id, 'maintainer');

            INSERT INTO agent_credentials (space_id, team_id, label, token_hash, scopes, expires_at)
            VALUES (
                v_space_id,
                v_team_id,
                v_clean_label,
                p_token_hash,
                p_scopes,
                now() + make_interval(days => p_days)
            )
            RETURNING id, expires_at INTO v_cred_id, v_expires_at;

            INSERT INTO audit_events (space_id, team_id, action, entity_id, details)
            VALUES (
                v_space_id,
                v_team_id,
                'credential.issued',
                v_cred_id,
                jsonb_build_object('scopes', to_jsonb(p_scopes), 'label', v_clean_label, 'bootstrap', true)
            );

            RETURN jsonb_build_object(
                'space_id', v_space_id,
                'space_slug', p_space_slug,
                'team_id', v_team_id,
                'team_slug', p_team_slug,
                'credential_id', v_cred_id,
                'label', v_clean_label,
                'scopes', to_jsonb(p_scopes),
                'expires_at', v_expires_at
            );
        END;
        $$
    """)

    for sig in (
        "hub_list_team_members()",
        "hub_issue_team_member(text, text, text[], integer)",
        "hub_update_team_member(uuid, text, text[])",
        "hub_revoke_team_member(uuid)",
        "hub_rotate_team_member(uuid, text, integer)",
        "hub_admin_create_space_with_token(text, text, text, text, text[], integer)",
    ):
        op.execute(f"REVOKE ALL ON FUNCTION {sig} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {sig} TO {ROLE}")


def downgrade() -> None:
    for sig in (
        "hub_admin_create_space_with_token(text, text, text, text, text[], integer)",
        "hub_rotate_team_member(uuid, text, integer)",
        "hub_revoke_team_member(uuid)",
        "hub_update_team_member(uuid, text, text[])",
        "hub_issue_team_member(text, text, text[], integer)",
        "hub_list_team_members()",
    ):
        op.execute(f"DROP FUNCTION IF EXISTS {sig}")
