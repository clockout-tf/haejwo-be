"""양식 검증 메타데이터 저장 키를 정식 이름으로 변경한다."""

import sqlalchemy as sa
from alembic import op

LEGACY_KEY = "_flow_poc_verification"
CURRENT_KEY = "x-flow-verification"

revision = "0040_flow_verification_metadata"
down_revision = "0039_poc_owner_not_null"
branch_labels = None
depends_on = None


def _renamed_schema(schema: object, source: str, target: str) -> dict | None:
    if not isinstance(schema, dict) or source not in schema:
        return None

    metadata = schema[source]
    if not isinstance(metadata, dict):
        raise RuntimeError("양식 검증 메타데이터 형식이 올바르지 않습니다.")

    if target in schema and schema[target] != metadata:
        raise RuntimeError("서로 다른 양식 검증 메타데이터가 함께 저장되어 있습니다.")

    updated = dict(schema)
    del updated[source]
    updated[target] = metadata
    return updated


def _rename_metadata_key(source: str, target: str) -> None:
    connection = op.get_bind()
    templates = sa.Table("report_templates", sa.MetaData(), autoload_with=connection)
    query = sa.select(templates.c.id, templates.c["schema"])
    rows = connection.execute(query).mappings().all()
    updates = []

    for row in rows:
        updated = _renamed_schema(row["schema"], source, target)
        if updated is not None:
            updates.append((row["id"], updated))

    for template_id, schema in updates:
        connection.execute(
            sa.update(templates)
            .where(templates.c.id == template_id)
            .values({"schema": schema})
        )


def upgrade() -> None:
    _rename_metadata_key(LEGACY_KEY, CURRENT_KEY)


def downgrade() -> None:
    _rename_metadata_key(CURRENT_KEY, LEGACY_KEY)
