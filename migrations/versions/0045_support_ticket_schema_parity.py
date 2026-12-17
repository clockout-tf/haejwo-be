"""Repair support-ticket retention checks on upgraded databases."""

from uuid import uuid4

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


def _check_definitions(connection, table_name: str) -> dict[str, tuple[str, bool]]:
    rows = connection.execute(
        sa.text(
            "SELECT conname, pg_get_expr(conbin, conrelid), convalidated "
            "FROM pg_constraint WHERE conrelid = CAST(:table_name AS regclass) "
            "AND contype = 'c'"
        ),
        {"table_name": table_name},
    )
    return {name: (expression, validated) for name, expression, validated in rows}


def _verify_existing_checks(connection, existing: dict[str, tuple[str, bool]]) -> None:
    common = CHECKS.keys() & existing.keys()
    if not common:
        return

    temporary_table = f"support_ticket_check_{uuid4().hex}"
    connection.execute(
        sa.text(
            f'CREATE TEMPORARY TABLE "{temporary_table}" '
            "(LIKE support_tickets) ON COMMIT DROP"
        )
    )
    for name in common:
        connection.execute(
            sa.text(
                f'ALTER TABLE "{temporary_table}" ADD CONSTRAINT "{name}" '
                f"CHECK ({CHECKS[name]})"
            )
        )
    expected = _check_definitions(connection, f'pg_temp."{temporary_table}"')
    for name in common:
        if existing[name] != expected[name]:
            raise RuntimeError(
                f"support_tickets 기존 제약 {name}이 계약과 일치하지 않습니다."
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

    existing = _check_definitions(connection, "support_tickets")
    _verify_existing_checks(connection, existing)
    for name, expression in CHECKS.items():
        if name in existing:
            continue
        op.create_check_constraint(name, "support_tickets", expression)


def downgrade() -> None:
    # These checks already belong to the metadata contract before this repair.
    # Keep them on rollback; an earlier owning-table migration removes the table.
    return None
