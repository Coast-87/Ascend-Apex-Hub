"""Add durable processing state to Command Center dialogue messages."""

import sqlalchemy as sa
from alembic import op

revision = "0029_command_center_message_queue"
down_revision = "0028_command_center"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "command_center_messages",
        sa.Column(
            "processing_status",
            sa.String(24),
            nullable=False,
            server_default=sa.text("'queued'"),
        ),
    )
    op.add_column(
        "command_center_messages",
        sa.Column(
            "attempt_count", sa.Integer, nullable=False, server_default=sa.text("0")
        ),
    )
    op.add_column(
        "command_center_messages",
        sa.Column(
            "available_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.add_column(
        "command_center_messages",
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "command_center_messages",
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "command_center_messages",
        sa.Column(
            "error_message",
            sa.String(1000),
            nullable=False,
            server_default=sa.text("''"),
        ),
    )
    # Pre-queue messages have no execution contract. Mark them terminal so an
    # upgrade cannot replay historical user prompts through the new worker.
    op.execute(
        sa.text(
            """
            UPDATE command_center_messages
            SET processing_status = CASE
                WHEN role = 'assistant' THEN 'completed'
                ELSE 'cancelled'
            END,
            completed_at = CASE
                WHEN role = 'assistant' THEN COALESCE(created_at, now())
                ELSE NULL
            END
            """
        )
    )
    op.create_check_constraint(
        "ck_command_center_messages_processing_status",
        "command_center_messages",
        "processing_status IN ('queued','running','completed','failed','cancelled')",
    )
    op.create_index(
        "ix_command_center_messages_queue",
        "command_center_messages",
        ["processing_status", "available_at", "created_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_command_center_messages_queue", table_name="command_center_messages"
    )
    op.drop_constraint(
        "ck_command_center_messages_processing_status",
        "command_center_messages",
        type_="check",
    )
    for column in (
        "error_message",
        "completed_at",
        "claimed_at",
        "available_at",
        "attempt_count",
        "processing_status",
    ):
        op.drop_column("command_center_messages", column)
