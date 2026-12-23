"""Add KB curation queue and optional snapshot materialized digest for L3 P0."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0032_kb_curation_and_audit_cache"
down_revision = "0031_self_profile"
branch_labels = None
depends_on = None

API_ROLE = "apex_hub_api"
WORKER_ROLE = "apex_hub_worker"
SPACE_PREDICATE = "space_id = NULLIF(current_setting('apex.space_id', true), '')::uuid"
TABLE = "kb_curation_items"


def upgrade() -> None:
    op.add_column(
        "op_snapshots",
        sa.Column("materialized_sha256", sa.String(64), nullable=True),
    )

    op.create_table(
        TABLE,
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
        sa.Column("team_id", UUID(as_uuid=True), nullable=True),
        sa.Column(
            "op_slug",
            sa.String(80),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column("curation_kind", sa.String(40), nullable=False),
        sa.Column("source_kind", sa.String(40), nullable=False),
        sa.Column("source_run_id", UUID(as_uuid=True), nullable=True),
        sa.Column("source_probe_id", UUID(as_uuid=True), nullable=True),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column(
            "draft_payload_json",
            JSONB,
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "evidence_payload_json",
            JSONB,
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "target_entry_ids_json",
            JSONB,
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "confidence",
            sa.String(16),
            nullable=False,
            server_default=sa.text("'medium'"),
        ),
        sa.Column(
            "status",
            sa.String(24),
            nullable=False,
            server_default=sa.text("'pending_curate'"),
        ),
        sa.Column("proposal_id", UUID(as_uuid=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["space_id", "team_id", "proposal_id"],
            ["proposals.space_id", "proposals.team_id", "proposals.id"],
            name="fk_kb_curation_items_proposal_scoped",
        ),
        sa.Column(
            "dedupe_key",
            sa.String(64),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "review_note",
            sa.String(500),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "created_by",
            sa.String(120),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "reviewed_by",
            sa.String(120),
            nullable=False,
            server_default=sa.text("''"),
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
            "curation_kind IN ("
            "'STRUCTURIZE_DRAFT',"
            "'GENERALIZE_CROSS_OP',"
            "'MERGE_DUPLICATES',"
            "'SPLIT_CONFLICT_SCOPE',"
            "'DEPRECATE_STALE'"
            ")",
            name="ck_kb_curation_items_kind",
        ),
        sa.CheckConstraint(
            "source_kind IN ("
            "'judge_promoted',"
            "'judge_rejection',"
            "'mcp_propose',"
            "'periodic_scan'"
            ")",
            name="ck_kb_curation_items_source",
        ),
        sa.CheckConstraint(
            "confidence IN ('low','medium','high')",
            name="ck_kb_curation_items_confidence",
        ),
        sa.CheckConstraint(
            "status IN ('pending_curate','ready_review','auto_submitted','approved','dismissed')",
            name="ck_kb_curation_items_status",
        ),
    )
    op.create_index(
        "ix_kb_curation_items_space_status_time",
        TABLE,
        ["space_id", "status", "created_at"],
    )
    op.create_index(
        "ix_kb_curation_items_space_op_run",
        TABLE,
        ["space_id", "op_slug", "source_run_id"],
    )
    op.create_index(
        "ix_kb_curation_items_space_dedupe",
        TABLE,
        ["space_id", "dedupe_key"],
    )

    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {TABLE} TO {API_ROLE}")
    op.execute(
        f"CREATE POLICY apex_runtime_all ON {TABLE} FOR ALL TO {API_ROLE} "
        f"USING ({SPACE_PREDICATE}) WITH CHECK ({SPACE_PREDICATE})"
    )
    op.execute(
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {TABLE} TO {WORKER_ROLE}"
    )
    op.execute(
        f"CREATE POLICY apex_worker_all ON {TABLE} FOR ALL TO {WORKER_ROLE} "
        "USING (true) WITH CHECK (true)"
    )


def downgrade() -> None:
    op.execute(f"DROP POLICY IF EXISTS apex_worker_all ON {TABLE}")
    op.execute(
        f"REVOKE SELECT, INSERT, UPDATE, DELETE ON TABLE {TABLE} FROM {WORKER_ROLE}"
    )
    op.execute(f"DROP POLICY IF EXISTS apex_runtime_all ON {TABLE}")
    op.execute(
        f"REVOKE SELECT, INSERT, UPDATE, DELETE ON TABLE {TABLE} FROM {API_ROLE}"
    )
    op.execute(f"ALTER TABLE {TABLE} DISABLE ROW LEVEL SECURITY")
    op.drop_index("ix_kb_curation_items_space_dedupe", table_name=TABLE)
    op.drop_index("ix_kb_curation_items_space_op_run", table_name=TABLE)
    op.drop_index("ix_kb_curation_items_space_status_time", table_name=TABLE)
    op.drop_table(TABLE)
    op.drop_column("op_snapshots", "materialized_sha256")
