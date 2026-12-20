"""Add team invite links with RLS and SECURITY DEFINER preview/redeem helpers."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0018_team_invites"
down_revision = "0017_worker_spaces_lock"
branch_labels = None
depends_on = None

API_ROLE = "apex_hub_api"
WORKER_ROLE = "apex_hub_worker"
SPACE_PREDICATE = "space_id = NULLIF(current_setting('apex.space_id', true), '')::uuid"


def upgrade() -> None:
    op.create_table(
        "team_invites",
        sa.Column(
            "id",
            UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "space_id",
            UUID(as_uuid=True),
            sa.ForeignKey("spaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "team_id",
            UUID(as_uuid=True),
            sa.ForeignKey("teams.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("code_hash", sa.String(length=64), nullable=False, unique=True),
        sa.Column(
            "role",
            sa.String(length=24),
            nullable=False,
            server_default=sa.text("'contributor'"),
        ),
        sa.Column(
            "max_uses",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("10"),
        ),
        sa.Column(
            "used_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_by",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "role IN ('reader','contributor','maintainer')",
            name="ck_team_invites_role",
        ),
        sa.CheckConstraint("max_uses > 0", name="ck_team_invites_max_uses"),
        sa.CheckConstraint("used_count >= 0", name="ck_team_invites_used_count"),
    )
    op.create_index(
        "ix_team_invites_space",
        "team_invites",
        ["space_id", "created_at"],
    )

    op.execute("ALTER TABLE team_invites ENABLE ROW LEVEL SECURITY")
    op.execute(
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE team_invites TO {API_ROLE}"
    )
    op.execute(
        f"CREATE POLICY apex_runtime_all ON team_invites "
        f"FOR ALL TO {API_ROLE} "
        f"USING ({SPACE_PREDICATE}) WITH CHECK ({SPACE_PREDICATE})"
    )
    op.execute(f"GRANT SELECT, UPDATE ON TABLE team_invites TO {WORKER_ROLE}")
    op.execute(
        f"CREATE POLICY apex_worker_select ON team_invites "
        f"FOR SELECT TO {WORKER_ROLE} USING (true)"
    )
    op.execute(
        f"CREATE POLICY apex_worker_update ON team_invites "
        f"FOR UPDATE TO {WORKER_ROLE} USING (true) WITH CHECK (true)"
    )

    op.execute("""
        CREATE OR REPLACE FUNCTION hub_preview_invite(p_code_hash text)
        RETURNS jsonb
        LANGUAGE sql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $$
            SELECT jsonb_build_object(
                'valid', true,
                'team_slug', t.slug,
                'space_slug', s.slug,
                'role', ti.role,
                'expires_at', ti.expires_at,
                'remaining_uses', ti.max_uses - ti.used_count
            )
            FROM team_invites ti
            JOIN spaces s ON s.id = ti.space_id
            JOIN teams t ON t.id = ti.team_id
            WHERE ti.code_hash = p_code_hash
              AND ti.revoked_at IS NULL
              AND ti.expires_at > now()
              AND ti.used_count < ti.max_uses
            LIMIT 1
        $$
    """)

    op.execute("""
        CREATE OR REPLACE FUNCTION hub_redeem_invite(
            p_code_hash text,
            p_username text,
            p_display_name text,
            p_password_hash text
        )
        RETURNS jsonb
        LANGUAGE plpgsql
        SECURITY DEFINER
        SET search_path = public, pg_temp
        AS $$
        DECLARE
            v_invite team_invites%ROWTYPE;
            v_uname text := left(lower(btrim(COALESCE(p_username, ''))), 80);
            v_dname text;
            v_uid uuid;
        BEGIN
            IF v_uname = '' THEN
                RETURN jsonb_build_object('error', 'INVALID_USERNAME');
            END IF;

            SELECT * INTO v_invite
            FROM team_invites
            WHERE code_hash = p_code_hash
            FOR UPDATE;

            IF NOT FOUND THEN
                RETURN jsonb_build_object('error', 'INVITE_NOT_FOUND');
            END IF;

            IF v_invite.revoked_at IS NOT NULL THEN
                RETURN jsonb_build_object('error', 'INVITE_REVOKED');
            END IF;

            IF v_invite.expires_at <= now() THEN
                RETURN jsonb_build_object('error', 'INVITE_EXPIRED');
            END IF;

            IF v_invite.used_count >= v_invite.max_uses THEN
                RETURN jsonb_build_object('error', 'INVITE_EXHAUSTED');
            END IF;

            SELECT id INTO v_uid
            FROM users
            WHERE lower(btrim(username)) = v_uname
            LIMIT 1;

            IF v_uid IS NOT NULL THEN
                RETURN jsonb_build_object('error', 'USERNAME_TAKEN');
            END IF;

            v_dname := COALESCE(NULLIF(left(btrim(COALESCE(p_display_name, '')), 80), ''), v_uname);

            BEGIN
                INSERT INTO users (username, display_name, password_hash)
                VALUES (v_uname, v_dname, p_password_hash)
                RETURNING id INTO v_uid;
            EXCEPTION WHEN unique_violation THEN
                RETURN jsonb_build_object('error', 'USERNAME_TAKEN');
            END;

            INSERT INTO user_memberships (user_id, space_id, team_id, role)
            VALUES (v_uid, v_invite.space_id, v_invite.team_id, v_invite.role)
            ON CONFLICT (user_id, space_id, team_id) DO NOTHING;

            UPDATE team_invites
            SET used_count = used_count + 1
            WHERE id = v_invite.id;

            INSERT INTO audit_events (space_id, team_id, action, entity_id, details)
            VALUES (
                v_invite.space_id,
                v_invite.team_id,
                'member.joined_via_invite',
                v_uid,
                jsonb_build_object(
                    'invite_id', v_invite.id,
                    'username', v_uname,
                    'display_name', v_dname,
                    'role', v_invite.role
                )
            );

            RETURN jsonb_build_object(
                'user_id', v_uid,
                'username', v_uname,
                'display_name', v_dname,
                'space_id', v_invite.space_id,
                'team_id', v_invite.team_id,
                'role', v_invite.role
            );
        END;
        $$
    """)

    for sig in (
        "hub_preview_invite(text)",
        "hub_redeem_invite(text, text, text, text)",
    ):
        op.execute(f"REVOKE ALL ON FUNCTION {sig} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {sig} TO {API_ROLE}")


def downgrade() -> None:
    for sig in (
        "hub_redeem_invite(text, text, text, text)",
        "hub_preview_invite(text)",
    ):
        op.execute(f"DROP FUNCTION IF EXISTS {sig}")

    op.execute("DROP POLICY IF EXISTS apex_worker_update ON team_invites")
    op.execute("DROP POLICY IF EXISTS apex_worker_select ON team_invites")
    op.execute(f"REVOKE SELECT, UPDATE ON TABLE team_invites FROM {WORKER_ROLE}")
    op.execute("DROP POLICY IF EXISTS apex_runtime_all ON team_invites")
    op.execute(
        f"REVOKE SELECT, INSERT, UPDATE, DELETE ON TABLE team_invites FROM {API_ROLE}"
    )
    op.execute("ALTER TABLE team_invites DISABLE ROW LEVEL SECURITY")

    op.drop_index("ix_team_invites_space", table_name="team_invites")
    op.drop_table("team_invites")
