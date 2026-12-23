"""Bind ExperimentRun to CommandCenterTask orders and store normalized mechanism_tags (L3 P1)."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0033_order_binding_and_mechanism_tags"
down_revision = "0032_kb_curation_and_audit_cache"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "experiment_runs",
        sa.Column(
            "command_task_id",
            UUID(as_uuid=True),
            sa.ForeignKey("command_center_tasks.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column(
        "experiment_runs",
        sa.Column(
            "mechanism_tags_json",
            JSONB,
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )
    op.create_index(
        "ix_experiment_runs_command_task_id",
        "experiment_runs",
        ["command_task_id"],
    )
    op.add_column(
        "command_center_tasks",
        sa.Column("source_council_round_id", UUID(as_uuid=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("command_center_tasks", "source_council_round_id")
    op.drop_index("ix_experiment_runs_command_task_id", table_name="experiment_runs")
    op.drop_column("experiment_runs", "mechanism_tags_json")
    op.drop_column("experiment_runs", "command_task_id")
