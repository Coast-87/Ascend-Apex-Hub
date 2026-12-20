"""Add scoped command-center state, reports, tasks, presence and dialogue tables."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0028_command_center"
down_revision = "0027_eval_dispatch_attempt"
branch_labels = None
depends_on = None

API_ROLE = "apex_hub_api"
WORKER_ROLE = "apex_hub_worker"
SPACE_PREDICATE = "space_id = NULLIF(current_setting('apex.space_id', true), '')::uuid"
TABLES = (
    "command_center_reports",
    "command_center_tasks",
    "command_center_task_events",
    "command_center_agent_presence",
    "command_center_threads",
    "command_center_messages",
)


def _common_id_space():
    return [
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
    ]


def upgrade() -> None:
    op.create_table(
        "command_center_reports",
        *_common_id_space(),
        sa.Column(
            "scope_type", sa.String(16), nullable=False, server_default=sa.text("'op'")
        ),
        sa.Column("op_slug", sa.String(80), nullable=True),
        sa.Column("source_role", sa.String(32), nullable=False),
        sa.Column(
            "source_agent_id",
            sa.String(120),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "report_kind",
            sa.String(40),
            nullable=False,
            server_default=sa.text("'status'"),
        ),
        sa.Column("summary", sa.String(1000), nullable=False),
        sa.Column(
            "facts_json", JSONB, nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
        sa.Column(
            "evidence_refs_json",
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
        sa.Column("priority", sa.Integer, nullable=False, server_default=sa.text("50")),
        sa.Column("consumed_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "scope_type IN ('global','op')", name="ck_command_center_reports_scope"
        ),
        sa.CheckConstraint(
            "confidence IN ('low','medium','high')",
            name="ck_command_center_reports_confidence",
        ),
    )
    op.create_index(
        "ix_command_center_reports_space_op_time",
        "command_center_reports",
        ["space_id", "op_slug", "created_at"],
    )

    op.create_table(
        "command_center_tasks",
        *_common_id_space(),
        sa.Column("op_slug", sa.String(80), nullable=False),
        sa.Column("bucket_key", sa.String(80)),
        sa.Column(
            "parent_task_id",
            UUID(as_uuid=True),
            sa.ForeignKey("command_center_tasks.id", ondelete="SET NULL"),
        ),
        sa.Column(
            "source_report_id",
            UUID(as_uuid=True),
            sa.ForeignKey("command_center_reports.id", ondelete="SET NULL"),
        ),
        sa.Column("task_kind", sa.String(40), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("goal", sa.Text, nullable=False, server_default=sa.text("''")),
        sa.Column(
            "hypothesis", sa.String(600), nullable=False, server_default=sa.text("''")
        ),
        sa.Column(
            "target_path", sa.String(200), nullable=False, server_default=sa.text("''")
        ),
        sa.Column(
            "mechanism_tags_json",
            JSONB,
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "expected_signal",
            sa.String(500),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "abort_rule", sa.String(500), nullable=False, server_default=sa.text("''")
        ),
        sa.Column(
            "evidence_required_json",
            JSONB,
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "target_agent_id",
            sa.String(120),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column("priority", sa.Integer, nullable=False, server_default=sa.text("50")),
        sa.Column(
            "approval_status",
            sa.String(24),
            nullable=False,
            server_default=sa.text("'not_required'"),
        ),
        sa.Column(
            "status",
            sa.String(24),
            nullable=False,
            server_default=sa.text("'proposed'"),
        ),
        sa.Column(
            "result_json", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column(
            "verification_json",
            JSONB,
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "created_by", sa.String(120), nullable=False, server_default=sa.text("''")
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("acknowledged_at", sa.DateTime(timezone=True)),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "status IN ('proposed','queued','acknowledged','running','waiting_evidence','verified','failed','blocked','superseded','expired','cancelled')",
            name="ck_command_center_tasks_status",
        ),
        sa.CheckConstraint(
            "approval_status IN ('not_required','pending','approved','rejected')",
            name="ck_command_center_tasks_approval",
        ),
    )
    op.create_index(
        "ix_command_center_tasks_space_op_status",
        "command_center_tasks",
        ["space_id", "op_slug", "status", "priority"],
    )

    op.create_table(
        "command_center_task_events",
        *_common_id_space(),
        sa.Column(
            "task_id",
            UUID(as_uuid=True),
            sa.ForeignKey("command_center_tasks.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("from_status", sa.String(24)),
        sa.Column("to_status", sa.String(24), nullable=False),
        sa.Column(
            "actor_id", sa.String(120), nullable=False, server_default=sa.text("''")
        ),
        sa.Column(
            "reason", sa.String(600), nullable=False, server_default=sa.text("''")
        ),
        sa.Column(
            "payload_json", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_index(
        "ix_command_center_task_events_task_time",
        "command_center_task_events",
        ["task_id", "created_at"],
    )

    op.create_table(
        "command_center_agent_presence",
        *_common_id_space(),
        sa.Column("agent_id", sa.String(120), nullable=False),
        sa.Column("role", sa.String(32), nullable=False),
        sa.Column("op_slug", sa.String(80)),
        sa.Column(
            "status", sa.String(24), nullable=False, server_default=sa.text("'idle'")
        ),
        sa.Column(
            "current_task_id",
            UUID(as_uuid=True),
            sa.ForeignKey("command_center_tasks.id", ondelete="SET NULL"),
        ),
        sa.Column("last_heartbeat_at", sa.DateTime(timezone=True)),
        sa.Column(
            "last_report", sa.String(1000), nullable=False, server_default=sa.text("''")
        ),
        sa.Column(
            "blocked_reason",
            sa.String(500),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "metadata_json",
            JSONB,
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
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
            "status IN ('idle','observing','summarizing','planning','waiting_probe','waiting_eval','reporting','blocked','offline','stale')",
            name="ck_command_center_agent_presence_status",
        ),
        sa.UniqueConstraint(
            "space_id", "agent_id", name="uq_command_center_agent_presence_space_agent"
        ),
    )
    op.create_index(
        "ix_command_center_agent_presence_space_op",
        "command_center_agent_presence",
        ["space_id", "op_slug", "status"],
    )

    op.create_table(
        "command_center_threads",
        *_common_id_space(),
        sa.Column(
            "mode", sa.String(24), nullable=False, server_default=sa.text("'global'")
        ),
        sa.Column("focus_op_slug", sa.String(80)),
        sa.Column(
            "title",
            sa.String(160),
            nullable=False,
            server_default=sa.text("'总指挥对话'"),
        ),
        sa.Column(
            "status", sa.String(24), nullable=False, server_default=sa.text("'active'")
        ),
        sa.Column(
            "summary_json", JSONB, nullable=False, server_default=sa.text("'{}'::jsonb")
        ),
        sa.Column(
            "created_by", sa.String(120), nullable=False, server_default=sa.text("''")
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
            "mode IN ('global','focused_op','command_review')",
            name="ck_command_center_threads_mode",
        ),
    )
    op.create_index(
        "ix_command_center_threads_space_updated",
        "command_center_threads",
        ["space_id", "updated_at"],
    )

    op.create_table(
        "command_center_messages",
        *_common_id_space(),
        sa.Column(
            "thread_id",
            UUID(as_uuid=True),
            sa.ForeignKey("command_center_threads.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("role", sa.String(24), nullable=False),
        sa.Column("content", sa.Text, nullable=False),
        sa.Column(
            "intent",
            sa.String(40),
            nullable=False,
            server_default=sa.text("'ask_status'"),
        ),
        sa.Column("focus_op_slug", sa.String(80)),
        sa.Column(
            "context_hash", sa.String(64), nullable=False, server_default=sa.text("''")
        ),
        sa.Column(
            "response_json",
            JSONB,
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_index(
        "ix_command_center_messages_thread_time",
        "command_center_messages",
        ["thread_id", "created_at"],
    )

    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {table} TO {API_ROLE}"
        )
        op.execute(
            f"CREATE POLICY apex_runtime_all ON {table} FOR ALL TO {API_ROLE} USING ({SPACE_PREDICATE}) WITH CHECK ({SPACE_PREDICATE})"
        )
        op.execute(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {table} TO {WORKER_ROLE}"
        )
        op.execute(
            f"CREATE POLICY apex_worker_all ON {table} FOR ALL TO {WORKER_ROLE} USING (true) WITH CHECK (true)"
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
    for index, table in (
        ("ix_command_center_messages_thread_time", "command_center_messages"),
        ("ix_command_center_threads_space_updated", "command_center_threads"),
        ("ix_command_center_agent_presence_space_op", "command_center_agent_presence"),
        ("ix_command_center_task_events_task_time", "command_center_task_events"),
        ("ix_command_center_tasks_space_op_status", "command_center_tasks"),
        ("ix_command_center_reports_space_op_time", "command_center_reports"),
    ):
        op.drop_index(index, table_name=table)
    for table in reversed(TABLES):
        op.drop_table(table)
