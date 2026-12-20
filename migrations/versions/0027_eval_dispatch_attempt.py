"""Add dispatch generation metadata to EvalJob for stale worker protection."""

import sqlalchemy as sa
from alembic import op

revision = "0027_eval_dispatch_attempt"
down_revision = "0026_probe_result_correlation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "eval_jobs",
        sa.Column("dispatch_token", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "eval_jobs",
        sa.Column(
            "dispatch_attempt",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.create_index(
        "uq_judge_submissions_space_submission_id",
        "judge_submissions",
        ["space_id", "submission_id"],
        unique=True,
        postgresql_where=sa.text("submission_id IS NOT NULL AND submission_id <> ''"),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_judge_submissions_space_submission_id",
        table_name="judge_submissions",
    )
    op.drop_column("eval_jobs", "dispatch_attempt")
    op.drop_column("eval_jobs", "dispatch_token")
