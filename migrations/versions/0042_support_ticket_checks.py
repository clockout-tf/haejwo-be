"""Add active-row and purge checks to support tickets created after revision 0002."""

import sqlalchemy as sa
from alembic import op

revision = "0042_support_ticket_checks"
down_revision = "0041_company_run_resume"
branch_labels = None
depends_on = None

CHECKS = {
    "ck7_support_tickets_minimum": (
        "access_state <> 'purged' OR "
        "owner_id IS NULL AND type IS NULL AND status IS NULL AND updated_at IS NULL"
    ),
    "ck7_support_tickets_required": (
        "access_state <> 'active' OR "
        "owner_id IS NOT NULL AND type IS NOT NULL "
        "AND status IS NOT NULL AND updated_at IS NOT NULL"
    ),
}


def upgrade() -> None:
    connection = op.get_bind()
    existing = {
        constraint["name"]
        for constraint in sa.inspect(connection).get_check_constraints(
            "support_tickets"
        )
    }
    for name, condition in CHECKS.items():
        if name in existing:
            op.drop_constraint(name, "support_tickets", type_="check")
        op.create_check_constraint(name, "support_tickets", condition)


def downgrade() -> None:
    raise RuntimeError("문의 보존 제약은 백업 복원 없이 제거하지 않습니다.")
