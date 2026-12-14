"""Keep company documents, file references and uploads outside account ownership."""

import sqlalchemy as sa
from alembic import op

from app.platform.database.schema import metadata

revision = "0026_poc_company_documents"
down_revision = "0025_poc_company_retirement"
branch_labels = None
depends_on = None

FIELDS = {
    "file_refs": ("owner_kind", "owner_company_id", "created_by"),
    "upload_reservations": ("owner_kind", "owner_company_id", "actor_user_id"),
    "documents": ("owner_kind", "owner_company_id", "work_context", "created_by"),
    "document_versions": (
        "owner_kind",
        "owner_company_id",
        "source_copy_version_id",
        "created_by",
    ),
    "resource_grants": ("owner_company_id",),
}


def add_fields(connection, name: str) -> None:
    columns = {field["name"] for field in sa.inspect(connection).get_columns(name)}
    for field in FIELDS[name]:
        if field in columns:
            continue
        specification = metadata.tables[name].c[field]
        op.add_column(name, sa.Column(field, specification.type, nullable=True))
        for foreign in specification.foreign_keys:
            op.create_foreign_key(
                foreign.name,
                name,
                foreign.column.table.name,
                [field],
                [foreign.column.name],
                ondelete=foreign.ondelete,
            )
            op.create_index(f"ix_{name}_{field}", name, [field])


def replace_check(connection, name: str, check_name: str) -> None:
    constraint = next(
        check for check in metadata.tables[name].constraints if check.name == check_name
    )
    existing = sa.inspect(connection).get_check_constraints(name)
    if any(check["name"] == check_name for check in existing):
        op.drop_constraint(check_name, name, type_="check")
    op.create_check_constraint(
        check_name,
        name,
        str(
            constraint.sqltext.compile(
                dialect=connection.dialect, compile_kwargs={"literal_binds": True}
            )
        ),
    )


def upgrade() -> None:
    connection = op.get_bind()
    for name in FIELDS:
        add_fields(connection, name)
    for name in FIELDS:
        table = metadata.tables[name]
        if "owner_id" not in table.c:
            continue
        connection.execute(
            table.update()
            .where(table.c.owner_id.is_not(None), table.c.owner_kind.is_(None))
            .values(owner_kind="user")
        )
        op.alter_column(name, "owner_id", nullable=True)
        if not table.c.owner_kind.nullable:
            op.alter_column(name, "owner_kind", nullable=False)
        replace_check(connection, name, f"ck_{name}_owner_scope")
    replace_check(connection, "documents", "ck7_documents_required")
    replace_check(connection, "documents", "ck7_documents_minimum")
    name = "upload_reservations"
    replace_check(connection, name, "ck_upload_reservations_0")
    for constraint in sa.inspect(connection).get_unique_constraints(name):
        if constraint["column_names"] == ["owner_id", "upload_key"]:
            op.drop_constraint(constraint["name"], name, type_="unique")
    for index in metadata.tables[name].indexes:
        if index.name.startswith("uq_upload_reservations_"):
            index.create(connection, checkfirst=True)


def downgrade() -> None:
    raise RuntimeError("회사 자료 생성 전 만든 격리 스냅샷으로 복원하세요.")
