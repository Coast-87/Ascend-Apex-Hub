"""Probe plans, immutable event log and attempt reservations."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0037_probe_protocol"
down_revision = "0036_research_entries"
branch_labels = None
depends_on = None


def _base():
    return [
        sa.Column(
            "id", UUID(), primary_key=True, server_default=sa.text("gen_random_uuid()")
        ),
        sa.Column(
            "space_id",
            UUID(),
            sa.ForeignKey("spaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("task_id", UUID(), nullable=False),
        sa.Column("actor_id", UUID(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    ]


def upgrade():
    op.create_table(
        "probe_events",
        *_base(),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("event_key", sa.String(64), nullable=False),
        sa.Column("question_key", sa.String(64)),
        sa.Column("payload", JSONB(), nullable=False),
        sa.UniqueConstraint("space_id", "kind", "event_key", name="uq_probe_event"),
    )
    op.create_index(
        "ix_probe_events_task",
        "probe_events",
        ["space_id", "task_id", "kind", "revision"],
    )
    op.create_index(
        "ix_probe_events_question", "probe_events", ["space_id", "kind", "question_key"]
    )
    op.create_table(
        "probe_attempts",
        *_base(),
        sa.Column("origin", sa.String(12), nullable=False),
        sa.Column("execution_key", sa.String(64), nullable=False),
        sa.Column("request_id", sa.String(200), nullable=False),
        sa.Column("account_ref", sa.String(200), nullable=False),
        sa.Column("op_slug", sa.String(80), nullable=False),
        sa.Column("period", sa.String(10), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("receipt_key", sa.String(64)),
        sa.CheckConstraint(
            "state IN ('reserved','claimed','uncertain','consumed','released')",
            name="ck_probe_attempt_state",
        ),
        sa.UniqueConstraint("space_id", "receipt_key", name="uq_probe_receipt"),
    )
    op.create_index(
        "ix_probe_attempt_budget", "probe_attempts", ["space_id", "period", "state"]
    )
    op.create_index(
        "uq_probe_open",
        "probe_attempts",
        ["space_id", "execution_key"],
        unique=True,
        postgresql_where=sa.text("state IN ('reserved','claimed','uncertain')"),
    )
    for table in ("probe_events", "probe_attempts"):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"GRANT SELECT, INSERT ON {table} TO apex_hub_api")
        op.execute(f"""CREATE POLICY {table}_space ON {table} FOR ALL TO apex_hub_api
        USING (space_id = NULLIF(current_setting('apex.space_id', true), '')::uuid)
        WITH CHECK (space_id = NULLIF(current_setting('apex.space_id', true), '')::uuid)""")
    op.execute(
        "GRANT UPDATE (state, lease_until, receipt_key) ON probe_attempts TO apex_hub_api"
    )


def downgrade():
    op.drop_table("probe_attempts")
    op.drop_table("probe_events")
