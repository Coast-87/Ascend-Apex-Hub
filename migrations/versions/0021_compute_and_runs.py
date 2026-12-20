"""Add compute and run tracking tables: npu_nodes, experiment_runs, eval_jobs."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0021_compute_and_runs"
down_revision = "0020_buckets_and_leases"
branch_labels = None
depends_on = None

API_ROLE = "apex_hub_api"
WORKER_ROLE = "apex_hub_worker"
SPACE_PREDICATE = "space_id = NULLIF(current_setting('apex.space_id', true), '')::uuid"
TABLES = ("npu_nodes", "experiment_runs", "eval_jobs")


def upgrade() -> None:
    op.create_table(
        "npu_nodes",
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
        sa.Column("name", sa.String(length=80), nullable=False),
        sa.Column(
            "mode",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'local'"),
        ),
        sa.Column(
            "device_id",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "soc_info_json",
            JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "owner_user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "visibility",
            sa.String(length=24),
            nullable=False,
            server_default=sa.text("'team_shared'"),
        ),
        sa.Column(
            "status",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'online'"),
        ),
        sa.Column("current_job_id", UUID(as_uuid=True), nullable=True),
        sa.Column(
            "last_heartbeat",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "mode IN ('local','ssh','auto','runner')",
            name="ck_npu_nodes_mode",
        ),
        sa.CheckConstraint(
            "visibility IN ('team_shared','personal_only')",
            name="ck_npu_nodes_visibility",
        ),
        sa.CheckConstraint(
            "status IN ('online','busy','offline')",
            name="ck_npu_nodes_status",
        ),
        sa.UniqueConstraint("space_id", "name", name="uq_npu_nodes_space_name"),
    )

    op.create_table(
        "experiment_runs",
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
            "bucket_id",
            UUID(as_uuid=True),
            sa.ForeignKey("op_buckets.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "level",
            sa.String(length=8),
            nullable=False,
            server_default=sa.text("'L1'"),
        ),
        sa.Column(
            "base_rev",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "snapshot_id",
            UUID(as_uuid=True),
            sa.ForeignKey("op_snapshots.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "author_user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "author_name",
            sa.String(length=80),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "agent_id",
            sa.String(length=120),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "hypothesis",
            sa.Text(),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "strategy_tag",
            sa.String(length=80),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "diff_patch",
            sa.Text(),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "applied_rule_ids_json",
            JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("local_proxy", sa.Float(), nullable=True),
        sa.Column("guard_passed", sa.Boolean(), nullable=True),
        sa.Column("accuracy_passed", sa.Boolean(), nullable=True),
        sa.Column("sanitizer_passed", sa.Boolean(), nullable=True),
        sa.Column(
            "pmu_summary_json",
            JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "probe_scores_json",
            JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("probe_median_score", sa.Float(), nullable=True),
        sa.Column("est_hid", sa.Float(), nullable=True),
        sa.Column("hv", sa.Float(), nullable=True),
        sa.Column(
            "decision",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'pending'"),
        ),
        sa.Column(
            "next_action",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'continue'"),
        ),
        sa.Column(
            "fail_reason",
            sa.String(length=500),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "is_counterexample",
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
    )
    op.create_index(
        "ix_experiment_runs_op_time",
        "experiment_runs",
        ["space_id", "op_slug", "created_at"],
    )

    op.create_table(
        "eval_jobs",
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
            "run_id",
            UUID(as_uuid=True),
            sa.ForeignKey("experiment_runs.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column(
            "node_id",
            UUID(as_uuid=True),
            sa.ForeignKey("npu_nodes.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "job_kind",
            sa.String(length=24),
            nullable=False,
            server_default=sa.text("'eval'"),
        ),
        sa.Column(
            "status",
            sa.String(length=24),
            nullable=False,
            server_default=sa.text("'queued'"),
        ),
        sa.Column(
            "step",
            sa.String(length=64),
            nullable=False,
            server_default=sa.text("'queued'"),
        ),
        sa.Column(
            "log_excerpt",
            sa.Text(),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "metrics_json",
            JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "payload_json",
            JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "job_kind IN ('eval','ab_verify')",
            name="ck_eval_jobs_job_kind",
        ),
        sa.CheckConstraint(
            "status IN ('queued','running','passed','failed','canceled')",
            name="ck_eval_jobs_status",
        ),
    )
    op.create_index(
        "ix_eval_jobs_queue",
        "eval_jobs",
        ["space_id", "status", "created_at"],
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

    op.drop_index("ix_eval_jobs_queue", table_name="eval_jobs")
    op.drop_table("eval_jobs")
    op.drop_index("ix_experiment_runs_op_time", table_name="experiment_runs")
    op.drop_table("experiment_runs")
    op.drop_table("npu_nodes")
