"""Add SECURITY DEFINER helper to remove a member from a team workspace safely."""

from alembic import op

revision = "0024_member_removal"
down_revision = "0023_skill_hot_update"
branch_labels = None
depends_on = None

ROLE = "apex_hub_api"


def upgrade() -> None:
    op.execute("""
        CREATE OR REPLACE FUNCTION hub_remove_team_account(
            p_target_user_id uuid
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
            v_maintainers integer;
            v_remaining_ws integer;
        BEGIN
            IF v_space_id IS NULL OR v_team_id IS NULL THEN
                RAISE EXCEPTION 'Missing authenticated team context';
            END IF;

            SELECT * INTO v_member
            FROM user_memberships
            WHERE user_id = p_target_user_id
              AND space_id = v_space_id
              AND team_id = v_team_id
            FOR UPDATE;
            IF NOT FOUND THEN
                RETURN NULL;
            END IF;

            IF v_member.role = 'maintainer' THEN
                SELECT count(*) INTO v_maintainers
                FROM user_memberships
                WHERE space_id = v_space_id
                  AND team_id = v_team_id
                  AND role = 'maintainer';
                IF v_maintainers <= 1 THEN
                    RETURN jsonb_build_object('error', 'LAST_MAINTAINER');
                END IF;
            END IF;

            SELECT * INTO v_user FROM users WHERE id = p_target_user_id;

            DELETE FROM user_memberships
            WHERE user_id = p_target_user_id
              AND space_id = v_space_id
              AND team_id = v_team_id;

            UPDATE agent_credentials
            SET revoked_at = COALESCE(revoked_at, now())
            WHERE owner_user_id = p_target_user_id
              AND space_id = v_space_id
              AND team_id = v_team_id;

            SELECT count(*) INTO v_remaining_ws
            FROM user_memberships
            WHERE user_id = p_target_user_id;

            IF v_remaining_ws = 0 THEN
                UPDATE user_sessions
                SET revoked_at = COALESCE(revoked_at, now()),
                    active_space_id = NULL,
                    active_team_id = NULL
                WHERE user_id = p_target_user_id
                  AND revoked_at IS NULL;
            ELSE
                UPDATE user_sessions
                SET active_space_id = NULL,
                    active_team_id = NULL
                WHERE user_id = p_target_user_id
                  AND active_space_id = v_space_id
                  AND active_team_id = v_team_id;
            END IF;

            INSERT INTO audit_events (space_id, team_id, action, entity_id, details)
            VALUES (
                v_space_id,
                v_team_id,
                'member.removed',
                p_target_user_id,
                jsonb_build_object(
                    'username', v_user.username,
                    'display_name', v_user.display_name,
                    'role', v_member.role
                )
            );

            RETURN jsonb_build_object(
                'user_id', p_target_user_id,
                'username', v_user.username,
                'display_name', v_user.display_name,
                'role', v_member.role,
                'removed', true
            );
        END;
        $$
    """)
    op.execute("REVOKE ALL ON FUNCTION hub_remove_team_account(uuid) FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION hub_remove_team_account(uuid) TO {ROLE}")


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS hub_remove_team_account(uuid)")
