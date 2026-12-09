"""Allow quickref snapshot file alongside index in release_files."""

from alembic import op

revision = "0010_release_files_quickref"
down_revision = "0009_production_role_split"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint("ck_release_files_file_id", "release_files", type_="check")
    op.create_check_constraint(
        "ck_release_files_file_id",
        "release_files",
        "(file_id IN ('index', 'quickref')) = (entry_id IS NULL)",
    )


def downgrade() -> None:
    op.drop_constraint("ck_release_files_file_id", "release_files", type_="check")
    op.create_check_constraint(
        "ck_release_files_file_id",
        "release_files",
        "(file_id = 'index') = (entry_id IS NULL)",
    )
