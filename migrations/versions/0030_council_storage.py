"""Isolate personal council history from space-wide command messages."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0030_council_storage"
down_revision = "0029_command_center_message_queue"
branch_labels = depends_on = None

OWNER = ["user_id", "space_id", "team_id"]
TABLES = ["council_notebooks", "council_threads", "council_rounds"]


def _owner(parent, key=None):
    return [
        sa.Column(
            "id", sa.UUID, primary_key=True, server_default=sa.text("gen_random_uuid()")
        ),
        *(sa.Column(name, sa.UUID, nullable=False) for name in OWNER),
        *([sa.Column(key, sa.UUID, nullable=False)] if key else []),
        sa.ForeignKeyConstraint(
            OWNER + ([key] if key else []),
            [f"{parent}.{k}" for k in OWNER + (["id"] if key else [])],
            ondelete="CASCADE",
        ),
    ]


def _time():
    return sa.Column(
        "created_at",
        sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.text("now()"),
    )


def upgrade():
    op.create_table(
        TABLES[0],
        *_owner("user_memberships"),
        sa.Column("op_slug", sa.String(80), nullable=False),
        sa.Column("bucket_key", sa.String(80), nullable=False),
        sa.Column("note", sa.String(500), nullable=False),
        sa.Column("revision", sa.Integer, nullable=False),
        sa.Column("evidence", sa.String(64), nullable=False),
        sa.UniqueConstraint(*OWNER, "id"),
        sa.UniqueConstraint(*OWNER, "op_slug", "bucket_key"),
    )
    op.create_table(
        TABLES[1],
        *_owner(TABLES[0], "notebook_id"),
        _time(),
        sa.UniqueConstraint(*OWNER, "id"),
    )
    op.create_index(
        "ix_council_notebook_time", TABLES[1], ["notebook_id", "created_at"]
    )
    op.create_table(
        TABLES[2],
        *_owner(TABLES[1], "thread_id"),
        _time(),
        sa.Column("request_id", sa.UUID, nullable=False),
        sa.Column("question", sa.Text, nullable=False),
        sa.Column("participants", JSONB, nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("revision", sa.Integer, nullable=False),
        sa.Column("evidence", sa.String(64), nullable=False),
        sa.Column("result", JSONB, nullable=False),
        sa.Column("claimed_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("thread_id", "request_id"),
        sa.CheckConstraint(
            "status IN ('queued','running','completed','partial','failed','cancelled','stale')",
            name="ck_council_round_status",
        ),
    )
    op.create_index("ix_council_round_time", TABLES[2], ["thread_id", "created_at"])
    op.create_index("ix_council_queue", TABLES[2], ["status", "created_at"])
    op.create_index(
        "uq_council_open",
        TABLES[2],
        ["thread_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('queued','running')"),
    )
    predicate = " AND ".join(
        f"{k} = NULLIF(current_setting('apex.{k}', true), '')::uuid" for k in OWNER
    )
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO apex_hub_api")
        op.execute(
            f"CREATE POLICY personal ON {table} TO apex_hub_api USING ({predicate}) WITH CHECK ({predicate})"
        )
        op.execute(f"GRANT SELECT ON {table} TO apex_hub_worker")
        op.execute(
            f"CREATE POLICY council_read ON {table} FOR SELECT TO apex_hub_worker USING (true)"
        )
    op.execute(
        "GRANT UPDATE (status, claimed_at, result) ON council_rounds TO apex_hub_worker"
    )
    op.execute(
        "CREATE POLICY council_write ON council_rounds FOR UPDATE TO apex_hub_worker USING (true) WITH CHECK (true)"
    )
    op.execute("""CREATE FUNCTION council_can_run(uid uuid, sid uuid, tid uuid)
        RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public AS $$
        SELECT EXISTS (SELECT 1 FROM public.user_memberships m JOIN public.users u ON u.id=m.user_id
          WHERE m.user_id=uid AND m.space_id=sid AND m.team_id=tid
          AND m.role IN ('contributor','maintainer') AND u.disabled_at IS NULL)
        $$""")
    op.execute("REVOKE ALL ON FUNCTION council_can_run(uuid,uuid,uuid) FROM PUBLIC")
    op.execute(
        "GRANT EXECUTE ON FUNCTION council_can_run(uuid,uuid,uuid) TO apex_hub_worker"
    )


def downgrade():
    op.execute("DROP FUNCTION council_can_run(uuid,uuid,uuid)")
    for table in reversed(TABLES):
        op.drop_table(table)
