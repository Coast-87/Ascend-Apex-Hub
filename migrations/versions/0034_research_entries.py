"""Add a private append-only evidence and scoring ledger."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0034_research_entries"
down_revision = "0033_order_binding_and_mechanism_tags"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "research_entries",
        sa.Column(
            "id", UUID(), primary_key=True, server_default=sa.text("gen_random_uuid()")
        ),
        sa.Column(
            "space_id",
            UUID(),
            sa.ForeignKey("spaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("scope_hash", sa.String(64), nullable=False),
        sa.Column("scope_json", JSONB(), nullable=False),
        sa.Column("entry_id", sa.String(200), nullable=False),
        sa.Column("kind", sa.String(24), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("actor_id", UUID(), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("record_json", JSONB(), nullable=False),
        sa.Column("result_json", JSONB(), nullable=False),
        sa.UniqueConstraint(
            "space_id", "scope_hash", "entry_id", name="uq_research_entry"
        ),
    )
    op.create_index(
        "ix_research_history",
        "research_entries",
        ["space_id", "scope_hash", "available_at"],
    )
    op.execute("ALTER TABLE research_entries ENABLE ROW LEVEL SECURITY")
    op.execute("GRANT SELECT, INSERT ON research_entries TO apex_hub_api")
    op.execute("""
        CREATE POLICY research_space ON research_entries FOR ALL TO apex_hub_api
        USING (space_id = NULLIF(current_setting('apex.space_id', true), '')::uuid)
        WITH CHECK (space_id = NULLIF(current_setting('apex.space_id', true), '')::uuid)
    """)


def downgrade() -> None:
    op.drop_table("research_entries")
