"""Persist company retirement separately from an employee account."""

import sqlalchemy as sa
from alembic import op

from app.platform.database.schema import metadata

revision = "0025_poc_company_retirement"
down_revision = "0024_poc_template_registration"
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    metadata.tables["company_purge_tasks"].create(connection, checkfirst=True)
    name = "service_operator_audit_events"
    action_check = next(
        check
        for check in metadata.tables[name].constraints
        if isinstance(check, sa.CheckConstraint) and check.name == f"ck_{name}_2"
    )
    op.drop_constraint(action_check.name, name, type_="check")
    op.create_check_constraint(action_check.name, name, str(action_check.sqltext))


def downgrade() -> None:
    raise RuntimeError("종료 처리 전에 만든 격리 스냅샷으로 복원하세요.")
