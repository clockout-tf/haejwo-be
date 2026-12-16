"""Store explicit run policies and their scope without changing older rows."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0021_poc_completion_policy"
down_revision = "0020_poc_company_registry"
branch_labels = None
depends_on = None


def upgrade() -> None:
    names = {
        col["name"] for col in sa.inspect(op.get_bind()).get_columns("workflow_runs")
    }
    for name, kind in {
        "work_context": JSONB,
        "completion_policy": sa.Text,
        "scope_values": JSONB,
    }.items():
        if name not in names:
            op.add_column("workflow_runs", sa.Column(name, kind(), nullable=True))


def downgrade() -> None:
    raise RuntimeError("개인 확정 완료 상태가 없는 복제본을 복원하세요.")
