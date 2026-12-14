"""Persist owners for approval, delivery, reminder and schedule descendants."""

import sqlalchemy as sa
from alembic import op

from app.platform.database.ownership import (
    OWNERSHIP_CHECK,
    OWNERSHIP_COLUMNS,
    PARENTS,
    install_ownership_triggers,
)
from app.platform.database.schema import metadata

revision = "0036_poc_inherited_ownership"
down_revision = "0035_poc_company_asset_delete"
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    inspector = sa.inspect(connection)
    for name in PARENTS:
        schema = metadata.tables[name]
        columns = {item["name"] for item in inspector.get_columns(name)}
        for key in OWNERSHIP_COLUMNS:
            if key in columns:
                continue
            column = schema.c[key]
            op.add_column(name, sa.Column(key, column.type, nullable=True))
            for foreign_key in column.foreign_keys:
                op.create_foreign_key(
                    foreign_key.name,
                    name,
                    foreign_key.column.table.name,
                    [key],
                    [foreign_key.column.name],
                    ondelete=foreign_key.ondelete,
                )
                op.create_index(f"ix_{name}_{key}", name, [key])

    # Company delivery already captured its company before this migration. Preserve
    # it even if the approval's normal minimum-retention transition ran since.
    connection.exec_driver_sql("""
        UPDATE delivery_messages SET ownership_kind = 'company'
        WHERE ownership_company_id IS NOT NULL AND ownership_kind IS NULL
          AND access_state <> 'purged'
    """)
    install_ownership_triggers(connection, set(PARENTS))
    for name in PARENTS:
        connection.exec_driver_sql(f"""
            UPDATE {name} SET ownership_kind = ownership_kind
            WHERE ownership_kind IS NULL OR access_state = 'purged'
        """)
        check = f"ck_{name}_inherited_owner"
        if check not in {
            item["name"] for item in inspector.get_check_constraints(name)
        }:
            op.create_check_constraint(check, name, OWNERSHIP_CHECK)


def downgrade() -> None:
    raise RuntimeError("파생 소유권 적용 전 저장한 복제본으로 복원하세요.")
