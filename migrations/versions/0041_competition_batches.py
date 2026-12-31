"""Keep all v3 data under the first batch and extend each lineage in place."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0041_competition_batches"
down_revision = "0040_team_ledger"

TEAM = ["space_id", "team_id"]
OP = [*TEAM, "batch_id", "problem_version_id", "op_slug"]
TABLES = (
    "workspaces",
    "operators",
    "submission_references",
    "source_grants",
    "probes",
    "knowledge_candidates",
    "submissions",
    "ledger_audits",
)


def upgrade():
    for name in TABLES:
        table = "v3_" + name
        op.add_column(
            table,
            sa.Column("batch_id", sa.String(32), nullable=False, server_default="b1"),
        )
        if name != "workspaces":
            op.add_column(
                table,
                sa.Column(
                    "problem_version_id",
                    sa.Integer(),
                    nullable=False,
                    server_default="1",
                ),
            )
        if name in {"probes", "submissions", "ledger_audits"}:
            op.add_column(
                table,
                sa.Column(
                    "evaluation_round_id",
                    sa.Integer(),
                    nullable=False,
                    server_default="1",
                ),
            )
    for column in (
        sa.Column("name", sa.String(64), nullable=False, server_default="第一批"),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("mode", sa.String(12), nullable=False, server_default="hidden"),
        sa.Column("total_points", sa.Integer(), nullable=True),
        sa.Column(
            "rounds", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
        sa.Column(
            "problem_versions",
            JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    ):
        op.add_column("v3_workspaces", column)

    # PostgreSQL truncates automatically generated constraint names. Match the
    # actual constraints by relation and column membership, including offline SQL.
    op.execute("""
        DO $$ DECLARE c record;
        BEGIN
          FOR c IN SELECT conname FROM pg_constraint
            WHERE conrelid='v3_operators'::regclass AND contype='f'
                  AND confrelid='v3_submissions'::regclass
          LOOP
            EXECUTE format('ALTER TABLE v3_operators DROP CONSTRAINT %I', c.conname);
          END LOOP;
          FOR c IN SELECT conrelid::regclass AS rel, conname FROM pg_constraint
              WHERE contype='u' AND (
                conrelid IN ('v3_workspaces'::regclass, 'v3_operators'::regclass,
                  'v3_source_grants'::regclass, 'v3_submission_references'::regclass)
                OR (conrelid='v3_submissions'::regclass AND
                    (SELECT attnum FROM pg_attribute WHERE attrelid=conrelid AND attname='op_slug')=ANY(conkey)))
          LOOP
            EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I', c.rel, c.conname);
          END LOOP;
        END $$;
    """)
    for name, table, columns in (
        ("workspace", "workspaces", [*TEAM, "batch_id"]),
        ("reference", "submission_references", OP),
        ("grant", "source_grants", [*OP, "user_id"]),
        ("operator", "operators", OP),
        ("rev", "submissions", [*OP, "track", "rev"]),
        ("pointer", "submissions", [*OP, "id"]),
    ):
        op.create_unique_constraint("uq_v31_" + name, "v3_" + table, columns)
    for column in ("latest_id", "golden_id", "previous_golden_id", "pending_id"):
        op.create_foreign_key(
            "fk_v31_" + column,
            "v3_operators",
            "v3_submissions",
            [*OP, column],
            [*OP, "id"],
        )
    op.drop_index("ix_v3_probes", table_name="v3_probes")
    op.create_index(
        "ix_v3_probes",
        "v3_probes",
        [
            *TEAM,
            "batch_id",
            "problem_version_id",
            "evaluation_round_id",
            "op_slug",
            "key",
        ],
    )
    op.execute("""INSERT INTO v3_workspaces(space_id,team_id,batch_id)
        SELECT space_id,team_id,'b1' FROM memberships ON CONFLICT DO NOTHING""")
    # Status maintenance never needs to change a batch configuration.
    op.execute("REVOKE INSERT,UPDATE ON v3_workspaces FROM apex_hub_worker")
    op.execute(
        "GRANT UPDATE (standings,trend,last_warning) ON v3_workspaces TO apex_hub_worker"
    )

    op.create_table(
        "v3_first_batch_history",
        sa.Column(
            "id",
            sa.Uuid(),
            server_default=sa.text("gen_random_uuid()"),
            primary_key=True,
        ),
        sa.Column("space_id", sa.Uuid(), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("op_slug", sa.String(80), nullable=False),
        sa.Column("legacy_id", sa.Uuid(), nullable=False),
        sa.Column("data", JSONB(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(TEAM, ["memberships.space_id", "memberships.team_id"]),
        sa.UniqueConstraint(*TEAM, "kind", "legacy_id"),
        sa.CheckConstraint("kind IN ('operator','submission','probe')"),
    )
    op.create_index(
        "ix_v31_history_op", "v3_first_batch_history", [*TEAM, "op_slug", "created_at"]
    )
    op.execute("ALTER TABLE v3_first_batch_history ENABLE ROW LEVEL SECURITY")
    op.execute("GRANT SELECT ON v3_first_batch_history TO apex_hub_api")
    op.execute("""CREATE POLICY team_read ON v3_first_batch_history FOR SELECT TO apex_hub_api USING (
        space_id = NULLIF(current_setting('apex.space_id',true),'')::uuid
        AND team_id = NULLIF(current_setting('apex.team_id',true),'')::uuid)""")


def downgrade():
    raise RuntimeError(
        "Multiple batches cannot be merged without losing history. Restore a backup."
    )
