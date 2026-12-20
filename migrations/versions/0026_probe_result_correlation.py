"""Correlate probe records with experiment runs and Judge submissions."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision = "0026_probe_result_correlation"
down_revision = "0025_commander_and_probes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "probe_records",
        sa.Column(
            "run_id",
            UUID(as_uuid=True),
            sa.ForeignKey("experiment_runs.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column(
        "probe_records",
        sa.Column(
            "judge_submission_id",
            UUID(as_uuid=True),
            sa.ForeignKey("judge_submissions.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column(
        "probe_records",
        sa.Column(
            "attempt_no", sa.Integer(), nullable=False, server_default=sa.text("1")
        ),
    )
    op.add_column(
        "probe_records",
        sa.Column(
            "total_attempts", sa.Integer(), nullable=False, server_default=sa.text("1")
        ),
    )
    op.add_column(
        "probe_records",
        sa.Column("reported_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_probe_records_space_run_time",
        "probe_records",
        ["space_id", "run_id", "created_at"],
    )
    op.create_index(
        "ix_probe_records_space_judge",
        "probe_records",
        ["space_id", "judge_submission_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_probe_records_space_judge", table_name="probe_records")
    op.drop_index("ix_probe_records_space_run_time", table_name="probe_records")
    op.drop_column("probe_records", "reported_at")
    op.drop_column("probe_records", "total_attempts")
    op.drop_column("probe_records", "attempt_no")
    op.drop_column("probe_records", "judge_submission_id")
    op.drop_column("probe_records", "run_id")
