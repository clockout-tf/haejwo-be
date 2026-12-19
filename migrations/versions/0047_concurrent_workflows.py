"""Allow multiple manual workflows per owner, keeping one owner per run."""

import sqlalchemy as sa
from alembic import op

revision = "0047_concurrent_workflows"
down_revision = "0046_warning_ack"
branch_labels = None
depends_on = None


def _replace_key(columns: list[str]) -> None:
    connection = op.get_bind()
    op.execute("LOCK TABLE active_slots IN ACCESS EXCLUSIVE MODE")
    key = sa.inspect(connection).get_pk_constraint("active_slots")
    if key["constrained_columns"] == columns:
        return
    if columns == ["owner_id"] and connection.scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM active_slots GROUP BY owner_id HAVING count(*) > 1)"
        )
    ):
        raise RuntimeError(
            "여러 업무를 진행 중인 사용자가 있어 이전 슬롯 구조로 복원할 수 없습니다."
        )
    op.drop_constraint(key["name"], "active_slots", type_="primary")
    op.create_primary_key(key["name"], "active_slots", columns)


def upgrade() -> None:
    _replace_key(["owner_id", "run_id"])


def downgrade() -> None:
    _replace_key(["owner_id"])
