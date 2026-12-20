"""Add op_buckets and bucket_leases tables with space-scoped RLS."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0020_buckets_and_leases"
down_revision = "0019_workflow_core"
branch_labels = None
depends_on = None

API_ROLE = "apex_hub_api"
WORKER_ROLE = "apex_hub_worker"
SPACE_PREDICATE = "space_id = NULLIF(current_setting('apex.space_id', true), '')::uuid"
TABLES = ("op_buckets", "bucket_leases")


def upgrade() -> None:
    op.create_table(
        "op_buckets",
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
        sa.Column("bucket_key", sa.String(length=80), nullable=False),
        sa.Column(
            "size_band",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'TINY'"),
        ),
        sa.Column("label", sa.String(length=160), nullable=False),
        sa.Column(
            "status",
            sa.String(length=24),
            nullable=False,
            server_default=sa.text("'OPEN'"),
        ),
        sa.Column(
            "current_level",
            sa.String(length=8),
            nullable=False,
            server_default=sa.text("'L1'"),
        ),
        sa.Column(
            "fail_streak",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "tried_strategies_json",
            JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("last_w_bi_ratio", sa.Float(), nullable=True),
        sa.Column("floor_us", sa.Float(), nullable=True),
        sa.Column(
            "pmu_summary_json",
            JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "priority_weight",
            sa.Float(),
            nullable=False,
            server_default=sa.text("1.0"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "size_band IN ('TINY','MED','LARGE')",
            name="ck_op_buckets_size_band",
        ),
        sa.CheckConstraint(
            "status IN ('OPEN','FLOOR_LOCKED','SUFFICIENT','SATURATED')",
            name="ck_op_buckets_status",
        ),
        sa.CheckConstraint(
            "current_level IN ('L1','L2','L3','L4')",
            name="ck_op_buckets_current_level",
        ),
        sa.UniqueConstraint(
            "space_id",
            "op_slug",
            "bucket_key",
            name="uq_op_buckets_space_op_key",
        ),
    )

    op.create_table(
        "bucket_leases",
        sa.Column(
            "bucket_id",
            UUID(as_uuid=True),
            sa.ForeignKey("op_buckets.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "space_id",
            UUID(as_uuid=True),
            sa.ForeignKey("spaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("op_slug", sa.String(length=80), nullable=False),
        sa.Column(
            "holder_user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "holder_name",
            sa.String(length=80),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column("holder_agent_id", sa.String(length=120), nullable=False),
        sa.Column(
            "base_rev",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "progress_note",
            sa.String(length=500),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "leased_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_bucket_leases_expires",
        "bucket_leases",
        ["space_id", "expires_at"],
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

    op.drop_index("ix_bucket_leases_expires", table_name="bucket_leases")
    op.drop_table("bucket_leases")
    op.drop_table("op_buckets")
