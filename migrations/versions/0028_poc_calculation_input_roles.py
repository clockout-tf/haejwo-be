"""Pin the declared role of each structured input."""

import sqlalchemy as sa
from alembic import op

revision = "0028_poc_calculation_input_roles"
down_revision = "0027_poc_company_purge_manifest"
branch_labels = None
depends_on = None


def upgrade() -> None:
    columns = sa.inspect(op.get_bind()).get_columns("input_items")
    if not any(column["name"] == "role_id" for column in columns):
        op.add_column("input_items", sa.Column("role_id", sa.Text()))


def downgrade() -> None:
    raise RuntimeError("사용자 계산 자료 등록 전 복제본으로 복원하세요.")
