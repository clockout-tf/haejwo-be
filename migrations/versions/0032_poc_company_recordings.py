"""Give recordings and their audio/transcript rows independent scope."""

import sqlalchemy as sa
from alembic import op

from app.platform.database.schema import metadata

revision = "0032_poc_company_recordings"
down_revision = "0031_poc_company_schedules"
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    owned_fields = {
        "recordings": ("owner_kind", "owner_company_id"),
        "audio_chunks": ("ownership_kind", "ownership_user_id", "ownership_company_id"),
        "transcripts": ("ownership_kind", "ownership_user_id", "ownership_company_id"),
    }
    for name, fields in owned_fields.items():
        table = metadata.tables[name]
        columns = {
            column["name"] for column in sa.inspect(connection).get_columns(name)
        }
        for key in fields:
            if key in columns:
                continue
            field = table.c[key]
            op.add_column(name, sa.Column(key, field.type))
            for fk in field.foreign_keys:
                op.create_foreign_key(
                    fk.name,
                    name,
                    fk.column.table.name,
                    [key],
                    ["id"],
                    ondelete=fk.ondelete,
                )
                op.create_index(f"ix_{name}_{key}", name, [key])
        recordings = metadata.tables["recordings"]
        if name == "recordings":
            connection.execute(
                table.update()
                .where(table.c.owner_id.is_not(None), table.c.owner_kind.is_(None))
                .values(owner_kind="user")
            )
        else:
            connection.execute(
                table.update()
                .where(
                    table.c.recording_id == recordings.c.id,
                    recordings.c.owner_id.is_not(None),
                    table.c.ownership_kind.is_(None),
                )
                .values(ownership_kind="user", ownership_user_id=recordings.c.owner_id)
            )
        constraints = [f"ck_{name}_owner_scope"]
        if name == "recordings":
            constraints.extend(("ck7_recordings_minimum", "ck7_recordings_required"))
        installed = {
            check["name"]
            for check in sa.inspect(connection).get_check_constraints(name)
        }
        for key in constraints:
            if key in installed:
                op.drop_constraint(key, name, type_="check")
            condition = next(
                check.sqltext for check in table.constraints if check.name == key
            )
            op.create_check_constraint(key, name, condition)


def downgrade() -> None:
    raise RuntimeError("회사 음성 저장을 시작하기 전 저장한 복제본으로 복원하세요.")
