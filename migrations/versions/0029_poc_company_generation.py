"""Persist company ownership through collection, jobs and report generation."""

import sqlalchemy as sa
from alembic import op

from app.platform.database.schema import metadata

revision = "0029_poc_company_generation"
down_revision = "0028_poc_calculation_input_roles"
branch_labels = None
depends_on = None

OWNED = ("reports", "report_revisions", "jobs")
FIELDS = {
    "input_items": ("ownership_kind", "ownership_user_id", "ownership_company_id"),
    "reports": ("owner_kind", "owner_company_id", "work_context"),
    "report_revisions": (
        "owner_kind",
        "owner_company_id",
        "work_context",
        "contributor_ids",
        "completion_policy",
    ),
    "jobs": (
        "owner_kind",
        "owner_company_id",
        "actor_user_id",
        "authz_revision",
        "assignment_epoch",
    ),
    "job_attempts": ("usage_company_id", "usage_actor_user_id"),
}


def _add_fields(connection, name: str) -> None:
    columns = {item["name"] for item in sa.inspect(connection).get_columns(name)}
    for field in FIELDS[name]:
        if field in columns:
            continue
        data = metadata.tables[name].c[field]
        op.add_column(name, sa.Column(field, data.type, nullable=True))
        for fk in data.foreign_keys:
            op.create_foreign_key(
                fk.name,
                name,
                fk.column.table.name,
                [field],
                [fk.column.name],
                ondelete=fk.ondelete,
            )
            op.create_index(f"ix_{name}_{field}", name, [field])


def _checks(connection, name: str, names: tuple[str, ...]) -> None:
    existing = {
        row["name"] for row in sa.inspect(connection).get_check_constraints(name)
    }
    for item in metadata.tables[name].constraints:
        if item.name not in names:
            continue
        if item.name in existing:
            op.drop_constraint(item.name, name, type_="check")
        op.create_check_constraint(
            item.name,
            name,
            str(
                item.sqltext.compile(
                    dialect=connection.dialect, compile_kwargs={"literal_binds": True}
                )
            ),
        )


def upgrade() -> None:
    connection = op.get_bind()
    for name in FIELDS:
        _add_fields(connection, name)
    for name in OWNED:
        table = metadata.tables[name]
        connection.execute(
            table.update()
            .where(
                table.c.owner_id.is_not(None),
                table.c.owner_kind.is_(None),
            )
            .values(owner_kind="user")
        )
        _checks(
            connection,
            name,
            (f"ck_{name}_owner_scope", f"ck7_{name}_minimum", f"ck7_{name}_required"),
        )
    items = metadata.tables["input_items"]
    runs = metadata.tables["workflow_runs"]
    connection.execute(
        items.update()
        .where(
            items.c.run_id == runs.c.id,
            items.c.ownership_kind.is_(None),
            sa.or_(runs.c.owner_id.is_not(None), runs.c.owner_company_id.is_not(None)),
        )
        .values(
            ownership_kind=sa.case(
                (runs.c.owner_company_id.is_not(None), "company"), else_="user"
            ),
            ownership_user_id=runs.c.owner_id,
            ownership_company_id=runs.c.owner_company_id,
        )
    )
    _checks(
        connection,
        "input_items",
        ("ck_gate_a_input_items_identity", "ck_input_items_company_owner"),
    )
    _checks(connection, "job_attempts", ("ck_job_attempts_usage_scope",))


def downgrade() -> None:
    raise RuntimeError("회사 보고서를 만들기 전 생성한 격리 스냅샷으로 복원하세요.")
