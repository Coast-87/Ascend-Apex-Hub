"""Create v3 tables after excluding legacy control-plane tables."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0040_team_ledger"
down_revision = "0039_mcp_oauth"

API = "apex_hub_api"
WORKER = "apex_hub_worker"
SCOPE = """space_id = NULLIF(current_setting('apex.space_id',true),'')::uuid
        AND team_id = NULLIF(current_setting('apex.team_id',true),'')::uuid"""
TABLES = [
    "v3_devices",
    "v3_knowledge_candidates",
    "v3_ledger_audits",
    "v3_ledger_policies",
    "v3_probes",
    "v3_submission_references",
    "v3_submissions",
    "v3_workspaces",
    "v3_operators",
    "v3_source_grants",
]


def upgrade():
    op.execute("""
    DO $$ BEGIN
      IF to_regclass('public.op_states') IS NOT NULL THEN
        RAISE EXCEPTION 'H11 detected. Use an isolated restore for the first batch.';
      END IF;
    END $$;
    """)
    op.create_table(
        "v3_devices",
        sa.Column("name", sa.String(length=80), nullable=False),
        sa.Column("reporter_id", sa.Uuid(), nullable=False),
        sa.Column("occupant", sa.String(), nullable=False),
        sa.Column("seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False
        ),
        sa.Column("space_id", sa.Uuid(), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["space_id", "team_id"],
            ["memberships.space_id", "memberships.team_id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("space_id", "team_id", "name"),
    )
    op.create_table(
        "v3_knowledge_candidates",
        sa.Column("author", sa.String(), nullable=False),
        sa.Column("data", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "status", sa.String(length=16), server_default="pending", nullable=False
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False
        ),
        sa.Column("space_id", sa.Uuid(), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["space_id", "team_id"],
            ["memberships.space_id", "memberships.team_id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_v3_candidates",
        "v3_knowledge_candidates",
        ["space_id", "team_id", "status", "created_at"],
        unique=False,
    )
    op.create_table(
        "v3_ledger_audits",
        sa.Column("action", sa.String(length=64), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=False),
        sa.Column("actor", sa.String(length=128), nullable=False),
        sa.Column("op_slug", sa.String(length=80), nullable=True),
        sa.Column("entry_id", sa.Uuid(), nullable=True),
        sa.Column("submission_id", sa.String(length=160), nullable=True),
        sa.Column("detail", sa.String(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False
        ),
        sa.Column("space_id", sa.Uuid(), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["space_id", "team_id"],
            ["memberships.space_id", "memberships.team_id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_v3_audit_recent",
        "v3_ledger_audits",
        ["space_id", "team_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_v3_audit_submission",
        "v3_ledger_audits",
        ["space_id", "team_id", "entry_id"],
        unique=False,
    )
    op.create_table(
        "v3_ledger_policies",
        sa.Column("lock_minutes", sa.Integer(), server_default="30", nullable=False),
        sa.Column("daily_main", sa.Integer(), server_default="100", nullable=False),
        sa.Column("daily_probe", sa.Integer(), server_default="100", nullable=False),
        sa.Column("recovery_reserve", sa.Integer(), server_default="3", nullable=False),
        sa.Column(
            "cutoff_locked",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False
        ),
        sa.Column("space_id", sa.Uuid(), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.CheckConstraint(
            "daily_probe >= 0 AND daily_main >= recovery_reserve AND recovery_reserve >= 0"
        ),
        sa.CheckConstraint("lock_minutes BETWEEN 30 AND 180"),
        sa.ForeignKeyConstraint(
            ["space_id", "team_id"],
            ["memberships.space_id", "memberships.team_id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("space_id", "team_id"),
    )
    op.create_table(
        "v3_probes",
        sa.Column("op_slug", sa.String(length=80), nullable=False),
        sa.Column("key", sa.String(length=64), nullable=False),
        sa.Column("hypothesis", sa.String(), nullable=False),
        sa.Column("author", sa.String(), nullable=False),
        sa.Column("owner_id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "result",
            postgresql.JSONB(none_as_null=True, astext_type=sa.Text()),
            nullable=True,
        ),
        sa.Column(
            "id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False
        ),
        sa.Column("space_id", sa.Uuid(), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["space_id", "team_id"],
            ["memberships.space_id", "memberships.team_id"],
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_v3_probes",
        "v3_probes",
        ["space_id", "team_id", "op_slug", "key"],
        unique=False,
    )
    op.create_table(
        "v3_submission_references",
        sa.Column("op_slug", sa.String(length=80), nullable=False),
        sa.Column("profile", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False
        ),
        sa.Column("space_id", sa.Uuid(), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["space_id", "team_id"],
            ["memberships.space_id", "memberships.team_id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("space_id", "team_id", "op_slug"),
    )
    op.create_table(
        "v3_submissions",
        sa.Column("request_id", sa.Uuid(), nullable=False),
        sa.Column("submission_id", sa.String(length=160), nullable=True),
        sa.Column("op_slug", sa.String(length=80), nullable=False),
        sa.Column("track", sa.String(length=8), nullable=False),
        sa.Column("kind", sa.String(length=8), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=False),
        sa.Column("author_id", sa.Uuid(), nullable=True),
        sa.Column("actor", sa.String(length=128), nullable=False),
        sa.Column("rev", sa.Integer(), nullable=False),
        sa.Column("parent_rev", sa.Integer(), nullable=True),
        sa.Column("golden_sha256", sa.String(length=64), nullable=True),
        sa.Column("git_parent", sa.String(length=128), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("files", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("tests", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("receipt", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "status", sa.String(length=8), server_default="pending", nullable=False
        ),
        sa.Column("result", sa.String(length=64), nullable=True),
        sa.Column("score", sa.Double(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("finalized_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False
        ),
        sa.Column("space_id", sa.Uuid(), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.CheckConstraint("kind IN ('first','retest','retry','restore')"),
        sa.CheckConstraint("status IN ('pending','final')"),
        sa.CheckConstraint("track IN ('main','probe')"),
        sa.CheckConstraint("track='main' OR kind <> 'restore'"),
        sa.ForeignKeyConstraint(
            ["space_id", "team_id"],
            ["memberships.space_id", "memberships.team_id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("space_id", "team_id", "op_slug", "id"),
        sa.UniqueConstraint("space_id", "team_id", "op_slug", "track", "rev"),
        sa.UniqueConstraint("space_id", "team_id", "request_id"),
        sa.UniqueConstraint("space_id", "team_id", "submission_id"),
    )
    op.create_index(
        "ix_v3_submissions_recent",
        "v3_submissions",
        ["space_id", "team_id", "created_at"],
        unique=False,
    )
    op.create_table(
        "v3_workspaces",
        sa.Column("team_name", sa.String(), server_default="", nullable=False),
        sa.Column("announcement", sa.String(), server_default="", nullable=False),
        sa.Column(
            "ops",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "notes",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "standings",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "trend",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "cookie_expiry",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("last_warning", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False
        ),
        sa.Column("space_id", sa.Uuid(), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["space_id", "team_id"],
            ["memberships.space_id", "memberships.team_id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("space_id", "team_id"),
    )
    op.create_table(
        "v3_operators",
        sa.Column("op_slug", sa.String(length=80), nullable=False),
        sa.Column("latest_id", sa.Uuid(), nullable=True),
        sa.Column("golden_id", sa.Uuid(), nullable=True),
        sa.Column("previous_golden_id", sa.Uuid(), nullable=True),
        sa.Column("pending_id", sa.Uuid(), nullable=True),
        sa.Column("lock_id", sa.Uuid(), nullable=True),
        sa.Column("holder_id", sa.Uuid(), nullable=True),
        sa.Column("holder_name", sa.String(length=128), nullable=True),
        sa.Column("web_owner", sa.Uuid(), nullable=True),
        sa.Column("delegated_agent", sa.Uuid(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False
        ),
        sa.Column("space_id", sa.Uuid(), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["space_id", "team_id", "op_slug", "golden_id"],
            [
                "v3_submissions.space_id",
                "v3_submissions.team_id",
                "v3_submissions.op_slug",
                "v3_submissions.id",
            ],
        ),
        sa.ForeignKeyConstraint(
            ["space_id", "team_id", "op_slug", "latest_id"],
            [
                "v3_submissions.space_id",
                "v3_submissions.team_id",
                "v3_submissions.op_slug",
                "v3_submissions.id",
            ],
        ),
        sa.ForeignKeyConstraint(
            ["space_id", "team_id", "op_slug", "pending_id"],
            [
                "v3_submissions.space_id",
                "v3_submissions.team_id",
                "v3_submissions.op_slug",
                "v3_submissions.id",
            ],
        ),
        sa.ForeignKeyConstraint(
            ["space_id", "team_id", "op_slug", "previous_golden_id"],
            [
                "v3_submissions.space_id",
                "v3_submissions.team_id",
                "v3_submissions.op_slug",
                "v3_submissions.id",
            ],
        ),
        sa.ForeignKeyConstraint(
            ["space_id", "team_id"],
            ["memberships.space_id", "memberships.team_id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("space_id", "team_id", "op_slug"),
    )
    op.create_table(
        "v3_source_grants",
        sa.Column("op_slug", sa.String(length=80), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column(
            "id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False
        ),
        sa.Column("space_id", sa.Uuid(), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id", "space_id", "team_id"],
            [
                "user_memberships.user_id",
                "user_memberships.space_id",
                "user_memberships.team_id",
            ],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("space_id", "team_id", "op_slug", "user_id"),
    )

    # Earlier releases allowed the governor to publish and verify its own inputs.
    # The fresh baseline only needs read access to the published snapshot.
    for privilege, tables in {
        "INSERT": (
            "knowledge_revisions",
            "revision_evidence",
            "releases",
            "release_heads",
            "release_entries",
            "release_files",
            "release_families",
            "publication_outbox",
            "evidence_verifications",
        ),
        "UPDATE": ("spaces", "release_heads", "team_invites"),
        "SELECT": ("team_invites", "publication_outbox"),
    }.items():
        for table in tables:
            op.execute(f"REVOKE {privilege} ON {table} FROM {WORKER}")
            op.execute(
                f"DROP POLICY IF EXISTS apex_worker_{privilege.lower()} ON {table}"
            )

    for table in TABLES:
        rights = {
            "v3_ledger_audits": "SELECT, INSERT",
            "v3_submissions": "SELECT, INSERT, UPDATE (submission_id, status, result, score, receipt, finalized_at)",
            "v3_source_grants": "SELECT, INSERT, DELETE",
        }.get(table, "SELECT, INSERT, UPDATE")
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"GRANT {rights} ON {table} TO {API}")
        op.execute(
            f"CREATE POLICY team_scope ON {table} TO {API} USING ({SCOPE}) WITH CHECK ({SCOPE})"
        )
    for table, rights in [
        ("v3_workspaces", "SELECT, INSERT, UPDATE"),
        ("v3_ledger_audits", "INSERT"),
    ]:
        op.execute(f"GRANT {rights} ON {table} TO {WORKER}")
        op.execute(
            f"CREATE POLICY status_worker ON {table} TO {WORKER} USING (true) WITH CHECK (true)"
        )


def downgrade():
    raise RuntimeError(
        "Archive and restore into an isolated database. A destructive downgrade is unsupported."
    )
