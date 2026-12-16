"""Apply the same output-retention check to upgraded and newly created schemas."""

from alembic import op

revision = "0038_poc_output_check_parity"
down_revision = "0037_poc_primary_scope"
branch_labels = None
depends_on = None


def upgrade() -> None:
    from app.platform.database.schema import metadata

    table = metadata.tables["report_outputs"]
    name = "ck7_report_outputs_minimum"
    check = next(item for item in table.constraints if item.name == name)
    # The dedicated inherited-owner check already enforces clearing all three
    # scope fields when an output is purged, including those added in 0036.
    op.drop_constraint(name, table.name, type_="check")
    op.create_check_constraint(name, table.name, check.sqltext)


def downgrade() -> None:
    raise RuntimeError("출력 제약 정리 전 저장한 복제본으로 복원하세요.")
