"""Record a company's approved sender without making the company depend on the account."""

import sqlalchemy as sa
from alembic import op

from app.platform.database.schema import metadata

revision = "0034_poc_company_sender"
down_revision = "0033_poc_company_templates"
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    for table_name, keys in {
        "review_requests": ("sender_user_id", "sender_integration_id"),
        "delivery_messages": ("sender_user_id", "ownership_company_id"),
    }.items():
        columns = {
            column["name"] for column in sa.inspect(connection).get_columns(table_name)
        }
        table = metadata.tables[table_name]
        for key in keys:
            if key in columns:
                continue
            field = table.c[key]
            dependency = next(iter(field.foreign_keys))
            op.add_column(table_name, sa.Column(key, field.type))
            op.create_foreign_key(
                dependency.name,
                table_name,
                dependency.column.table.name,
                [key],
                ["id"],
                ondelete=dependency.ondelete,
            )
            op.create_index(f"ix_{table_name}_{key}", table_name, [key])
        minimum = f"ck7_{table_name}_minimum"
        op.drop_constraint(minimum, table_name, type_="check")
        constraint = next(item for item in table.constraints if item.name == minimum)
        op.create_check_constraint(minimum, table_name, constraint.sqltext)


def downgrade() -> None:
    raise RuntimeError("회사 발송자 고정 전에 저장한 복제본으로 복원하세요.")
