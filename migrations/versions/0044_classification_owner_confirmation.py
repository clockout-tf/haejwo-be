"""Allow owner-confirmed personal classification changes."""

import sqlalchemy as sa
from alembic import op

revision = "0044_owner_confirmation"
down_revision = "0043_classification_policy"
branch_labels = None
depends_on = None

CONSTRAINT = "ck_classification_requests_1"
PREVIOUS_CHECK = "status IN ('pending','approved','rejected','expired')"
OWNER_CONFIRMATION_CHECK = (
    "status IN ('pending','approved','rejected','expired','owner_confirmed')"
)


def upgrade() -> None:
    connection = op.get_bind()
    checks = {
        check["name"]: check["sqltext"]
        for check in sa.inspect(connection).get_check_constraints(
            "classification_requests"
        )
    }
    current = checks.get(CONSTRAINT)
    if current is None:
        raise RuntimeError("classification_requests 상태 제약을 찾을 수 없습니다.")
    if "owner_confirmed" in current:
        return

    op.drop_constraint(CONSTRAINT, "classification_requests", type_="check")
    op.create_check_constraint(
        CONSTRAINT,
        "classification_requests",
        OWNER_CONFIRMATION_CHECK,
    )


def downgrade() -> None:
    connection = op.get_bind()
    exists = connection.execute(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM classification_requests "
            "WHERE status = 'owner_confirmed')"
        )
    ).scalar_one()
    if exists:
        raise RuntimeError(
            "owner_confirmed 요청이 존재하므로 상태 제약을 되돌릴 수 없습니다."
        )
    op.drop_constraint(CONSTRAINT, "classification_requests", type_="check")
    op.create_check_constraint(CONSTRAINT, "classification_requests", PREVIOUS_CHECK)
