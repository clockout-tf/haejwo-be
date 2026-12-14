"""Declare owner kinds already enforced as non-null by the scope constraints."""

from alembic import op

revision = "0039_poc_owner_not_null"
down_revision = "0038_poc_output_check_parity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("schedules", "backup_packages"):
        op.alter_column(table, "owner_kind", nullable=False)


def downgrade() -> None:
    for table in ("schedules", "backup_packages"):
        op.alter_column(table, "owner_kind", nullable=True)
