"""Give signed backup packages an exclusive user or company owner."""

import sqlalchemy as sa
from alembic import op

from app.platform.database.schema import metadata

revision = "0030_poc_company_backups"
down_revision = "0029_poc_company_generation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    table = metadata.tables["backup_packages"]
    inspector = sa.inspect(connection)
    columns = {column["name"]: column for column in inspector.get_columns(table.name)}
    if not columns["owner_id"]["nullable"]:
        op.alter_column(table.name, "owner_id", nullable=True)
    if "owner_kind" not in columns:
        op.add_column(table.name, sa.Column("owner_kind", table.c.owner_kind.type))
    if "owner_company_id" not in columns:
        field = table.c.owner_company_id
        op.add_column(table.name, sa.Column(field.name, field.type))
        fk = next(iter(field.foreign_keys))
        op.create_foreign_key(
            fk.name, table.name, "companies", [field.name], ["id"], ondelete="RESTRICT"
        )
        op.create_index(f"ix_{table.name}_{field.name}", table.name, [field.name])
    op.execute(
        table.update().where(table.c.owner_kind.is_(None)).values(owner_kind="user")
    )
    name = "ck_backup_packages_owner_scope"
    if name not in {
        check["name"] for check in inspector.get_check_constraints(table.name)
    }:
        constraint = next(check for check in table.constraints if check.name == name)
        op.create_check_constraint(name, table.name, constraint.sqltext)


def downgrade() -> None:
    raise RuntimeError("회사 백업 생성 전에 저장한 격리 스냅샷으로 복원하세요.")
