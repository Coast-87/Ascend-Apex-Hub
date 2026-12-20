"""Add judge_submitters, judge_submissions, and activity_events tables (zero cookie storage)."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0022_judge_and_feed"
down_revision = "0021_compute_and_runs"
branch_labels = None
depends_on = None

API_ROLE = "apex_hub_api"
WORKER_ROLE = "apex_hub_worker"
SPACE_PREDICATE = "space_id = NULLIF(current_setting('apex.space_id', true), '')::uuid"
TABLES = ("judge_submitters", "judge_submissions", "activity_events")


def upgrade() -> None:
    op.create_table(
        "judge_submitters",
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
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("label", sa.String(length=80), nullable=False),
        sa.Column(
            "owner_user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("cookie_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "daily_used",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "daily_limit",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("50"),
        ),
        sa.Column("last_submit_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "last_heartbeat",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "status",
            sa.String(length=24),
            nullable=False,
            server_default=sa.text("'online'"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "kind IN ('main','probe')",
            name="ck_judge_submitters_kind",
        ),
        sa.CheckConstraint(
            "status IN ('online','offline','cooldown')",
            name="ck_judge_submitters_status",
        ),
        sa.UniqueConstraint(
            "space_id", "label", name="uq_judge_submitters_space_label"
        ),
    )

    op.create_table(
        "judge_submissions",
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
            "run_id",
            UUID(as_uuid=True),
            sa.ForeignKey("experiment_runs.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "submitter_id",
            UUID(as_uuid=True),
            sa.ForeignKey("judge_submitters.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("action", sa.String(length=24), nullable=False),
        sa.Column("target_kind", sa.String(length=16), nullable=False),
        sa.Column(
            "snapshot_id",
            UUID(as_uuid=True),
            sa.ForeignKey("op_snapshots.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "queue_status",
            sa.String(length=24),
            nullable=False,
            server_default=sa.text("'queued'"),
        ),
        sa.Column("submission_id", sa.String(length=80), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=True),
        sa.Column("score", sa.Float(), nullable=True),
        sa.Column(
            "vis_times_json",
            JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "best_times_json",
            JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("est_hid", sa.Float(), nullable=True),
        sa.Column("hv", sa.Float(), nullable=True),
        sa.Column(
            "attempt_no",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
        sa.Column(
            "total_attempts",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
        sa.Column(
            "error_message",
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
        sa.Column("dispatched_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reported_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "action IN ('probe','promote_main','rollback_main')",
            name="ck_judge_submissions_action",
        ),
        sa.CheckConstraint(
            "target_kind IN ('main','probe')",
            name="ck_judge_submissions_target_kind",
        ),
        sa.CheckConstraint(
            "queue_status IN ('queued','dispatched','completed','failed','canceled')",
            name="ck_judge_submissions_queue_status",
        ),
    )
    op.create_index(
        "ix_judge_submissions_queue",
        "judge_submissions",
        ["space_id", "target_kind", "queue_status", "created_at"],
    )

    op.create_table(
        "activity_events",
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
        sa.Column("op_slug", sa.String(length=80), nullable=True),
        sa.Column(
            "actor_name",
            sa.String(length=80),
            nullable=False,
            server_default=sa.text("'system'"),
        ),
        sa.Column("kind", sa.String(length=48), nullable=False),
        sa.Column(
            "severity",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'info'"),
        ),
        sa.Column("summary", sa.String(length=500), nullable=False),
        sa.Column(
            "payload_json",
            JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "severity IN ('info','success','warn','error')",
            name="ck_activity_events_severity",
        ),
    )
    op.create_index(
        "ix_activity_events_feed",
        "activity_events",
        ["space_id", "created_at"],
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

    op.drop_index("ix_activity_events_feed", table_name="activity_events")
    op.drop_table("activity_events")
    op.drop_index("ix_judge_submissions_queue", table_name="judge_submissions")
    op.drop_table("judge_submissions")
    op.drop_table("judge_submitters")
