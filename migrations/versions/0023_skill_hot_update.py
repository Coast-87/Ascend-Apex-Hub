"""Add skill_releases and rule_effectiveness tables for hot-update governance."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0023_skill_hot_update"
down_revision = "0022_judge_and_feed"
branch_labels = None
depends_on = None

API_ROLE = "apex_hub_api"
WORKER_ROLE = "apex_hub_worker"
SPACE_PREDICATE = "space_id = NULLIF(current_setting('apex.space_id', true), '')::uuid"
TABLES = ("skill_releases", "rule_effectiveness")


def upgrade() -> None:
    op.create_table(
        "skill_releases",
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
        sa.Column("release_seq", sa.Integer(), nullable=False),
        sa.Column(
            "min_supported_core_ver",
            sa.String(length=24),
            nullable=False,
            server_default=sa.text("'1.0.0'"),
        ),
        sa.Column(
            "status",
            sa.String(length=24),
            nullable=False,
            server_default=sa.text("'CANARY'"),
        ),
        sa.Column(
            "overlay_rules_json",
            JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "revoked_rule_ids_json",
            JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "rendered_md",
            sa.Text(),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column("signature_ed25519", sa.String(length=256), nullable=True),
        sa.Column("signing_key_id", sa.String(length=80), nullable=True),
        sa.Column(
            "canary_runs_done",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "canary_target_runs",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("3"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "status IN ('CANARY','STABLE','REVOKED')",
            name="ck_skill_releases_status",
        ),
        sa.UniqueConstraint(
            "space_id", "release_seq", name="uq_skill_releases_space_seq"
        ),
    )

    op.create_table(
        "rule_effectiveness",
        sa.Column(
            "space_id",
            UUID(as_uuid=True),
            sa.ForeignKey("spaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("rule_id", sa.String(length=64), nullable=False),
        sa.Column("source_kind", sa.String(length=32), nullable=False),
        sa.Column(
            "scope_json",
            JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("action", sa.String(length=16), nullable=False),
        sa.Column("trigger_text", sa.String(length=300), nullable=False),
        sa.Column("rule_text", sa.String(length=500), nullable=False),
        sa.Column(
            "evidence_ids_json",
            JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "evidence_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "distinct_ops_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "applied_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "win_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "fail_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "counterexample_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "utility_score",
            sa.Float(),
            nullable=False,
            server_default=sa.text("0.0"),
        ),
        sa.Column(
            "state",
            sa.String(length=24),
            nullable=False,
            server_default=sa.text("'CANDIDATE'"),
        ),
        sa.Column(
            "canary_runs",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "canary_fails",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "conflict_verify_job_id",
            UUID(as_uuid=True),
            sa.ForeignKey("eval_jobs.id", ondelete="SET NULL"),
            nullable=True,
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
        sa.CheckConstraint(
            "source_kind IN ('cross_op_win','gate_fail_cluster','counterexample_cluster','friction_stat')",
            name="ck_rule_effectiveness_source_kind",
        ),
        sa.CheckConstraint(
            "action IN ('DO','AVOID')",
            name="ck_rule_effectiveness_action",
        ),
        sa.CheckConstraint(
            "state IN ('CANDIDATE','CANARY','ACTIVE','DEMOTED','AUTO_REJECTED','NEEDS_REVIEW')",
            name="ck_rule_effectiveness_state",
        ),
        sa.PrimaryKeyConstraint("space_id", "rule_id", name="pk_rule_effectiveness"),
    )
    op.create_index(
        "ix_rule_effectiveness_space_state",
        "rule_effectiveness",
        ["space_id", "state", "utility_score"],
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

    op.drop_index("ix_rule_effectiveness_space_state", table_name="rule_effectiveness")
    op.drop_table("rule_effectiveness")
    op.drop_table("skill_releases")
