"""Reuse account-independent purge leases for confirmed individual company assets."""

import sqlalchemy as sa
from alembic import op

from app.platform.database.schema import metadata

revision = "0035_poc_company_asset_delete"
down_revision = "0034_poc_company_sender"
branch_labels = None
depends_on = None


def upgrade() -> None:
    table = metadata.tables["company_purge_tasks"]
    columns = {
        column["name"] for column in sa.inspect(op.get_bind()).get_columns(table.name)
    }
    if "asset_id" not in columns:
        for field in (table.c.asset_kind, table.c.asset_id):
            op.add_column(table.name, sa.Column(field.name, field.type))
        check = next(
            item
            for item in table.constraints
            if item.name == "ck_company_purge_tasks_2"
        )
        op.create_check_constraint(check.name, table.name, check.sqltext)


def downgrade() -> None:
    raise RuntimeError("개별 회사 자산 삭제 등록 전 저장한 복제본으로 복원하세요.")
