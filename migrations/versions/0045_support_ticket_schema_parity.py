"""Repair support-ticket retention checks on upgraded databases."""

import sqlalchemy as sa
from alembic import op

revision = "0045_support_ticket_parity"
down_revision = "0044_owner_confirmation"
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

INVALID_EXISTING_ROWS = sa.text(
    """SELECT count(*) FROM support_tickets
    WHERE (access_state = 'purged' AND (
        owner_id IS NOT NULL OR type IS NOT NULL OR status IS NOT NULL
        OR updated_at IS NOT NULL
    )) OR (access_state = 'active' AND (
        owner_id IS NULL OR type IS NULL OR status IS NULL OR updated_at IS NULL
    ))"""
)


def upgrade() -> None:
    connection = op.get_bind()
    inspector = sa.inspect(connection)
    if not inspector.has_table("support_tickets"):
        raise RuntimeError(
            "support_tickets 테이블이 없어 parity 제약을 적용할 수 없습니다."
        )

    invalid_count = connection.execute(INVALID_EXISTING_ROWS).scalar_one()
    if invalid_count:
        raise RuntimeError(
            f"support_tickets 기존 행 {invalid_count}개가 보존 제약과 맞지 않습니다."
        )

    existing = {
        check["name"] for check in inspector.get_check_constraints("support_tickets")
    }
    for name, expression in CHECKS.items():
        if name in existing:
            continue
        op.create_check_constraint(name, "support_tickets", expression)


def downgrade() -> None:
    # These checks already belong to the metadata contract before this repair.
    # Keep them on rollback; an earlier owning-table migration removes the table.
    return None
