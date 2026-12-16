"""Keep company schedules and their occurrence settings independent of a user."""

import sqlalchemy as sa
from alembic import op

from app.platform.database.schema import metadata

revision = "0031_poc_company_schedules"
down_revision = "0030_poc_company_backups"
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    inspector = sa.inspect(connection)
    schedules = metadata.tables["schedules"]
    columns = {column["name"]: column for column in inspector.get_columns("schedules")}
    if not columns["owner_id"]["nullable"]:
        op.alter_column("schedules", "owner_id", nullable=True)
    for name in ("owner_kind", "owner_company_id", "assignee_user_id"):
        if name in columns:
            continue
        field = schedules.c[name]
        op.add_column("schedules", sa.Column(name, field.type))
        for fk in field.foreign_keys:
            op.create_foreign_key(
                fk.name,
                "schedules",
                fk.column.table.name,
                [name],
                ["id"],
                ondelete=fk.ondelete,
            )
            op.create_index(f"ix_schedules_{name}", "schedules", [name])
    op.execute(
        schedules.update()
        .where(schedules.c.owner_kind.is_(None))
        .values(owner_kind="user")
    )
    name = "ck_schedules_owner_scope"
    if name not in {
        check["name"] for check in inspector.get_check_constraints("schedules")
    }:
        ownership = next(check for check in schedules.constraints if check.name == name)
        op.create_check_constraint(name, "schedules", ownership.sqltext)
    if "settings_snapshot" not in {
        column["name"] for column in inspector.get_columns("schedule_occurrences")
    }:
        field = metadata.tables["schedule_occurrences"].c.settings_snapshot
        op.add_column("schedule_occurrences", sa.Column(field.name, field.type))


def downgrade() -> None:
    raise RuntimeError("회사 예약을 생성하기 전 저장한 복제본으로 복원하세요.")
