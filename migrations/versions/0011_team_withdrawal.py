"""Add team retirement and independent team purge tasks."""

import sqlalchemy as sa
from alembic import op

from app.platform.database.schema import metadata

revision = "0011_team_withdrawal"
down_revision = "0010_input_item_identity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    columns = {column["name"] for column in inspector.get_columns("organizations")}
    for column in (
        sa.Column("retired_at", sa.DateTime(timezone=True)),
        sa.Column("purge_due_at", sa.DateTime(timezone=True)),
        sa.Column("revision", sa.BigInteger(), nullable=False, server_default="1"),
    ):
        if column.name not in columns:
            op.add_column("organizations", column)
    metadata.tables["team_purge_tasks"].create(bind=bind, checkfirst=True)
    metadata.tables["service_operator_audit_events"].create(bind=bind, checkfirst=True)
    if bind.dialect.name == "postgresql":
        checks = {
            check["name"]
            for check in sa.inspect(bind).get_check_constraints("organizations")
        }
        for check in metadata.tables["organizations"].constraints:
            if isinstance(check, sa.CheckConstraint) and check.name not in checks:
                op.create_check_constraint(check.name, "organizations", check.sqltext)


def downgrade() -> None:
    raise RuntimeError("팀 탈퇴 마이그레이션은 자동으로 되돌릴 수 없습니다.")
