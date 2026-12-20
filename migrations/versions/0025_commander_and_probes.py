"""Add commander LLM config, prompt/dossier templates, tickets, directives, and unified probe ledger."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "0025_commander_and_probes"
down_revision = "0024_member_removal"
branch_labels = None
depends_on = None

API_ROLE = "apex_hub_api"
WORKER_ROLE = "apex_hub_worker"
SPACE_PREDICATE = "space_id = NULLIF(current_setting('apex.space_id', true), '')::uuid"
TABLES = (
    "llm_providers",
    "commander_profiles",
    "prompt_templates",
    "supervisor_tickets",
    "commander_directives",
    "probe_records",
    "probe_facts",
)


def upgrade() -> None:
    op.add_column(
        "op_states",
        sa.Column(
            "archetype",
            sa.String(length=40),
            nullable=False,
            server_default=sa.text("'MEMORY_BOUND'"),
        ),
    )
    op.add_column(
        "op_states",
        sa.Column(
            "dossier_json",
            JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )

    op.create_table(
        "llm_providers",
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
        sa.Column("name", sa.String(length=80), nullable=False),
        sa.Column("base_url", sa.String(length=300), nullable=False),
        sa.Column(
            "api_key_enc", sa.Text(), nullable=False, server_default=sa.text("''")
        ),
        sa.Column(
            "api_key_masked",
            sa.String(length=64),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "models_cache_json",
            JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "default_model",
            sa.String(length=120),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "is_active",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column(
            "created_by",
            sa.String(length=80),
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
        sa.UniqueConstraint("space_id", "name", name="uq_llm_providers_space_name"),
    )

    op.create_table(
        "commander_profiles",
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
        sa.Column("name", sa.String(length=80), nullable=False),
        sa.Column(
            "role_kind",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'commander'"),
        ),
        sa.Column(
            "provider_id",
            UUID(as_uuid=True),
            sa.ForeignKey("llm_providers.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "model_name",
            sa.String(length=120),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "system_prompt", sa.Text(), nullable=False, server_default=sa.text("''")
        ),
        sa.Column(
            "context_config_json",
            JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "trigger_config_json",
            JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "scope_type",
            sa.String(length=24),
            nullable=False,
            server_default=sa.text("'global'"),
        ),
        sa.Column(
            "scope_target",
            sa.String(length=80),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "auto_mode",
            sa.String(length=24),
            nullable=False,
            server_default=sa.text("'tiered_auto'"),
        ),
        sa.Column(
            "daily_call_limit",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("40"),
        ),
        sa.Column(
            "daily_calls_used",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column(
            "daily_calls_date",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "is_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("true"),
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
            "role_kind IN ('commander','supervisor','probe_analyst')",
            name="ck_commander_profiles_role_kind",
        ),
        sa.CheckConstraint(
            "scope_type IN ('global','archetype','op')",
            name="ck_commander_profiles_scope_type",
        ),
        sa.CheckConstraint(
            "auto_mode IN ('tiered_auto','full_auto','manual_approval')",
            name="ck_commander_profiles_auto_mode",
        ),
        sa.UniqueConstraint(
            "space_id", "name", name="uq_commander_profiles_space_name"
        ),
    )

    op.create_table(
        "prompt_templates",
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
        sa.Column("category", sa.String(length=24), nullable=False),
        sa.Column("template_key", sa.String(length=80), nullable=False),
        sa.Column("title", sa.String(length=140), nullable=False),
        sa.Column(
            "description",
            sa.String(length=400),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "content_json",
            JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "is_builtin",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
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
            "category IN ('prompt','archetype','dossier')",
            name="ck_prompt_templates_category",
        ),
        sa.UniqueConstraint(
            "space_id",
            "category",
            "template_key",
            name="uq_prompt_templates_space_cat_key",
        ),
    )

    op.create_table(
        "supervisor_tickets",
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
        sa.Column("op_slug", sa.String(length=80), nullable=False),
        sa.Column("bucket_key", sa.String(length=80), nullable=True),
        sa.Column("trigger_kind", sa.String(length=32), nullable=False),
        sa.Column(
            "severity",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'warn'"),
        ),
        sa.Column(
            "status",
            sa.String(length=24),
            nullable=False,
            server_default=sa.text("'open'"),
        ),
        sa.Column(
            "summary",
            sa.String(length=400),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "brief_snapshot_json",
            JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("llm_response_json", JSONB(), nullable=True),
        sa.Column(
            "resolution_summary",
            sa.String(length=600),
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
            "trigger_kind IN ('STUCK_NO_GAIN','CONTEXT_BLOAT','CORR_MISMATCH','SKILL_PLATEAU','PRE_MAIN_REVIEW','MANUAL_CALL')",
            name="ck_supervisor_tickets_trigger_kind",
        ),
        sa.CheckConstraint(
            "severity IN ('info','warn','critical')",
            name="ck_supervisor_tickets_severity",
        ),
        sa.CheckConstraint(
            "status IN ('open','running','resolved','pending_approval','dismissed','failed')",
            name="ck_supervisor_tickets_status",
        ),
    )
    op.create_index(
        "ix_supervisor_tickets_space_status",
        "supervisor_tickets",
        ["space_id", "status", "created_at"],
    )

    op.create_table(
        "commander_directives",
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
        sa.Column("op_slug", sa.String(length=80), nullable=False),
        sa.Column("bucket_key", sa.String(length=80), nullable=True),
        sa.Column(
            "ticket_id",
            UUID(as_uuid=True),
            sa.ForeignKey("supervisor_tickets.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "source",
            sa.String(length=24),
            nullable=False,
            server_default=sa.text("'human_captain'"),
        ),
        sa.Column("directive_kind", sa.String(length=24), nullable=False),
        sa.Column(
            "risk_level",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'low'"),
        ),
        sa.Column("title", sa.String(length=160), nullable=False),
        sa.Column("body", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column(
            "criteria_json",
            JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "priority", sa.Integer(), nullable=False, server_default=sa.text("50")
        ),
        sa.Column(
            "status",
            sa.String(length=24),
            nullable=False,
            server_default=sa.text("'active'"),
        ),
        sa.Column(
            "created_by",
            sa.String(length=80),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column("approved_by", sa.String(length=80), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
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
            "source IN ('ai_commander','human_captain','system_guard')",
            name="ck_commander_directives_source",
        ),
        sa.CheckConstraint(
            "directive_kind IN ('REDIRECT','BAN_HYPOTHESIS','FORCE_HANDOFF','REQUEST_PROBE','ESCALATE_HUMAN')",
            name="ck_commander_directives_kind",
        ),
        sa.CheckConstraint(
            "risk_level IN ('low','high')",
            name="ck_commander_directives_risk",
        ),
        sa.CheckConstraint(
            "status IN ('pending_approval','active','fulfilled','revoked','rejected')",
            name="ck_commander_directives_status",
        ),
    )
    op.create_index(
        "ix_commander_directives_space_op_status",
        "commander_directives",
        ["space_id", "op_slug", "status", "priority"],
    )

    op.create_table(
        "probe_records",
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
        sa.Column("op_slug", sa.String(length=80), nullable=False),
        sa.Column(
            "probe_kind",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'hidden_score'"),
        ),
        sa.Column("target_signature", sa.String(length=160), nullable=False),
        sa.Column(
            "hypothesis",
            sa.String(length=400),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "author_name",
            sa.String(length=80),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "status",
            sa.String(length=24),
            nullable=False,
            server_default=sa.text("'reserved'"),
        ),
        sa.Column("submission_id", sa.String(length=80), nullable=True),
        sa.Column("score", sa.Float(), nullable=True),
        sa.Column("vis_times_json", JSONB(), nullable=True),
        sa.Column("est_hid", sa.Float(), nullable=True),
        sa.Column("node_noise_tag", sa.String(length=32), nullable=True),
        sa.Column(
            "is_noise_only",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "raw_metrics_json",
            JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "conclusion",
            sa.String(length=600),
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
            "probe_kind IN ('shape_bisect','cold_scalar','hidden_score','node_noise','ab_verify','custom')",
            name="ck_probe_records_kind",
        ),
        sa.CheckConstraint(
            "status IN ('reserved','running','completed','failed','cancelled')",
            name="ck_probe_records_status",
        ),
    )
    op.create_index(
        "ix_probe_records_space_op_sig",
        "probe_records",
        ["space_id", "op_slug", "target_signature", "status"],
    )

    op.create_table(
        "probe_facts",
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
        sa.Column("op_slug", sa.String(length=80), nullable=False),
        sa.Column(
            "probe_record_id",
            UUID(as_uuid=True),
            sa.ForeignKey("probe_records.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "target_signature",
            sa.String(length=160),
            nullable=False,
            server_default=sa.text("''"),
        ),
        sa.Column(
            "category",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'general'"),
        ),
        sa.Column("fact_text", sa.String(length=600), nullable=False),
        sa.Column(
            "confidence",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'high'"),
        ),
        sa.Column(
            "status",
            sa.String(length=24),
            nullable=False,
            server_default=sa.text("'verified'"),
        ),
        sa.Column(
            "created_by",
            sa.String(length=80),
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
            "confidence IN ('low','medium','high')",
            name="ck_probe_facts_confidence",
        ),
        sa.CheckConstraint(
            "status IN ('verified','pinned','deprecated')",
            name="ck_probe_facts_status",
        ),
    )
    op.create_index(
        "ix_probe_facts_space_op_status",
        "probe_facts",
        ["space_id", "op_slug", "status"],
    )

    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {table} TO {API_ROLE}"
        )
        op.execute(
            f"CREATE POLICY apex_runtime_all ON {table} "
            f"FOR ALL TO {API_ROLE} "
            f"USING ({SPACE_PREDICATE}) WITH CHECK ({SPACE_PREDICATE})"
        )
        op.execute(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE {table} TO {WORKER_ROLE}"
        )
        op.execute(
            f"CREATE POLICY apex_worker_all ON {table} "
            f"FOR ALL TO {WORKER_ROLE} USING (true) WITH CHECK (true)"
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

    op.drop_index("ix_probe_facts_space_op_status", table_name="probe_facts")
    op.drop_table("probe_facts")
    op.drop_index("ix_probe_records_space_op_sig", table_name="probe_records")
    op.drop_table("probe_records")
    op.drop_index(
        "ix_commander_directives_space_op_status", table_name="commander_directives"
    )
    op.drop_table("commander_directives")
    op.drop_index("ix_supervisor_tickets_space_status", table_name="supervisor_tickets")
    op.drop_table("supervisor_tickets")
    op.drop_table("prompt_templates")
    op.drop_table("commander_profiles")
    op.drop_table("llm_providers")
    op.drop_column("op_states", "dossier_json")
    op.drop_column("op_states", "archetype")
