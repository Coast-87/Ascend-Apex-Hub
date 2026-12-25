"""Allow apex_hub_api to lock own space row (SELECT ... FOR UPDATE) during publication."""

from alembic import op

revision = "0034_api_spaces_lock_policy"
down_revision = "0033_order_binding_and_mechanism_tags"
branch_labels = None
depends_on = None

API_ROLE = "apex_hub_api"
SPACE_PRED = "id = NULLIF(current_setting('apex.space_id', true), '')::uuid"


def upgrade() -> None:
    op.execute(f"GRANT UPDATE (policy_version) ON TABLE spaces TO {API_ROLE}")
    op.execute(
        f"CREATE POLICY apex_runtime_spaces_update ON spaces "
        f"FOR UPDATE TO {API_ROLE} USING ({SPACE_PRED}) WITH CHECK ({SPACE_PRED})"
    )


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS apex_runtime_spaces_update ON spaces")
    op.execute(f"REVOKE UPDATE (policy_version) ON TABLE spaces FROM {API_ROLE}")
