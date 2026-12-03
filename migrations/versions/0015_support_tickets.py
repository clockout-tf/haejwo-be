"""Store support tickets, messages and single-claim email deliveries."""

import sqlalchemy as sa
from alembic import op

from app.platform.database.schema import metadata

revision = "0015_support_tickets"
down_revision = "0014_report_template_ownership"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    for table in ("support_tickets", "support_messages", "support_email_deliveries"):
        metadata.tables[table].create(bind, checkfirst=True)
    table = "service_operator_audit_events"
    name = "ck_service_operator_audit_events_2"
    checks = {
        c["name"]: c["sqltext"] for c in sa.inspect(bind).get_check_constraints(table)
    }
    if name in checks and "support_read" not in checks[name]:
        op.drop_constraint(name, table, type_="check")
        constraint = next(
            c for c in metadata.tables[table].constraints if c.name == name
        )
        op.create_check_constraint(name, table, str(constraint.sqltext))


def downgrade() -> None:
    raise RuntimeError("접수된 문의와 답변을 자동 삭제하지 않습니다.")
