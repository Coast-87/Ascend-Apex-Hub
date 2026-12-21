"""Add the self-service display-name update used by the account profile panel."""

from alembic import op

revision = "0031_self_profile"
down_revision = "0030_council_storage"
branch_labels = depends_on = None

ROLE = "apex_hub_api"


def upgrade() -> None:
    op.execute(
        """
        CREATE OR REPLACE FUNCTION hub_auth_update_profile(
            p_user_id uuid,
            p_display_name text
        )
        RETURNS jsonb
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $$
        DECLARE
            v_username text;
            v_display_name text;
        BEGIN
            UPDATE users
            SET display_name = trim(p_display_name)
            WHERE id = p_user_id
              AND disabled_at IS NULL
            RETURNING username, display_name
            INTO v_username, v_display_name;

            IF v_username IS NULL THEN
                RETURN NULL;
            END IF;

            RETURN jsonb_build_object(
                'username', v_username,
                'display_name', v_display_name
            );
        END;
        $$
        """
    )
    op.execute("REVOKE ALL ON FUNCTION hub_auth_update_profile(uuid, text) FROM PUBLIC")
    op.execute(
        f"GRANT EXECUTE ON FUNCTION hub_auth_update_profile(uuid, text) TO {ROLE}"
    )


def downgrade() -> None:
    op.execute("DROP FUNCTION IF EXISTS hub_auth_update_profile(uuid, text)")
