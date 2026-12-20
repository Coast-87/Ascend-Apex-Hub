"""Add workflow core tables: op_configs, op_snapshots, and op_states."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0019_workflow_core"
down_revision = "0018_team_invites"
branch_labels = None
depends_on = None

API_ROLE = "apex_hub_api"
WORKER_ROLE = "apex_hub_worker"
SPACE_PREDICATE = "space_id = NULLIF(current_setting('apex.space_id', true), '')::uuid"
TABLES = ("op_configs", "op_snapshots", "op_states")


def upgrade() -> None:
    op.create_table(
        "op_configs",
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
        sa.Column("op_slug", sa.String(length=80), nullable=False),
        sa.Column("problem_id", sa.String(length=64), nullable=True),
        sa.Column("display_name", sa.String(length=120), nullable=False),
        sa.Column(
            "difficulty_weight",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
        sa.Column(
            "cann_version",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'9.1.0'"),
        ),
        sa.Column(
            "bench_profile_json",
            JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "auto_promote_main",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column(
            "min_gain",
            sa.Float(),
            nullable=False,
            server_default=sa.text("0.8"),
        ),
        sa.Column(
            "large_shape_threshold_ratio",
            sa.Float(),
            nullable=False,
            server_default=sa.text("0.95"),
        ),
        sa.Column(
            "daily_reserve_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("3"),
        ),
        sa.Column(
            "rollback_locked",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("space_id", "op_slug", name="uq_op_configs_space_op"),
    )

    op.create_table(
        "op_snapshots",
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
        sa.Column("op_slug", sa.String(length=80), nullable=False),
        sa.Column("rev", sa.Integer(), nullable=False),
        sa.Column("parent_rev", sa.Integer(), nullable=True),
        sa.Column(
            "patch_text",
            sa.Text(),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "archive_path",
            sa.String(length=512),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column("archive_sha256", sa.String(length=64), nullable=False),
        sa.Column(
            "author_user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "is_golden",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "summary",
            sa.String(length=500),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint("rev >= 0", name="ck_op_snapshots_rev"),
        sa.UniqueConstraint(
            "space_id", "op_slug", "rev", name="uq_op_snapshots_space_op_rev"
        ),
    )

    op.create_table(
        "op_states",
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
        sa.Column("op_slug", sa.String(length=80), nullable=False),
        sa.Column(
            "base_rev",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "best_snapshot_id",
            UUID(as_uuid=True),
            sa.ForeignKey("op_snapshots.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "main_best_score",
            sa.Float(),
            nullable=False,
            server_default=sa.text("0.0"),
        ),
        sa.Column(
            "main_best_hv",
            sa.Float(),
            nullable=False,
            server_default=sa.text("0.0"),
        ),
        sa.Column("vis_mean", sa.Float(), nullable=True),
        sa.Column("est_hid", sa.Float(), nullable=True),
        sa.Column("online_rank", sa.Integer(), nullable=True),
        sa.Column("leader_score", sa.Float(), nullable=True),
        sa.Column("leader_score_clean", sa.Float(), nullable=True),
        sa.Column("target_cutoff", sa.Float(), nullable=True),
        sa.Column(
            "estimated_roi",
            sa.Float(),
            nullable=False,
            server_default=sa.text("0.0"),
        ),
        sa.Column(
            "route_track",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'BASIC_ARCH'"),
        ),
        sa.Column("corr_rho", sa.Float(), nullable=True),
        sa.Column("corr_tau", sa.Float(), nullable=True),
        sa.Column(
            "bench_mode",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'NORMAL'"),
        ),
        sa.Column(
            "no_gain_streak",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "counterexample_streak",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("last_new_signal_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("calibration_task_json", JSONB(), nullable=True),
        sa.Column("halt_report_json", JSONB(), nullable=True),
        sa.Column("last_board_sync_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "bench_mode IN ('NORMAL','CALIBRATE_BENCH','HALT_FOR_HUMAN')",
            name="ck_op_states_bench_mode",
        ),
        sa.UniqueConstraint("space_id", "op_slug", name="uq_op_states_space_op"),
    )

    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {table} TO {API_ROLE}"
        )
        op.execute(
            f"CREATE POLICY apex_runtime_all ON {table} "
            f"FOR ALL TO {API_ROLE} "
            f"USING ({SPACE_PREDICATE}) WITH CHECK ({SPACE_PREDICATE})"
        )
        op.execute(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {table} TO {WORKER_ROLE}"
        )
        op.execute(
            f"CREATE POLICY apex_worker_all ON {table} "
            f"FOR ALL TO {WORKER_ROLE} USING (true) WITH CHECK (true)"
        )


def downgrade() -> None:
    for table in reversed(TABLES):
        op.execute(f"DROP POLICY IF EXISTS apex_worker_all ON {table}")
        op.execute(
            f"REVOKE SELECT, INSERT, UPDATE, DELETE ON TABLE {table} FROM {WORKER_ROLE}"
        )
        op.execute(f"DROP POLICY IF EXISTS apex_runtime_all ON {table}")
        op.execute(
            f"REVOKE SELECT, INSERT, UPDATE, DELETE ON TABLE {table} FROM {API_ROLE}"
        )
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
        op.drop_table(table)
