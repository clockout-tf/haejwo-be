"""Mark private export outputs without touching existing review PDF bytes."""

import sqlalchemy as sa
from alembic import op

revision = "0023_poc_personal_exports"
down_revision = "0022_poc_company_work"
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    columns = {
        col["name"] for col in sa.inspect(connection).get_columns("report_outputs")
    }
    for name in ("purpose", "render_spec_digest", "document_digest"):
        if name not in columns:
            op.add_column("report_outputs", sa.Column(name, sa.Text(), nullable=True))
    check = "ck7_report_outputs_minimum"
    if check in {
        row["name"]
        for row in sa.inspect(connection).get_check_constraints("report_outputs")
    }:
        op.drop_constraint(check, "report_outputs", type_="check")
    table = sa.Table("report_outputs", sa.MetaData(), autoload_with=connection)
    from app.platform.database.schema import MINIMUM_FIELDS

    cleared = sa.and_(
        *(column.is_(None) for column in table.c if column.name not in MINIMUM_FIELDS)
    )
    op.create_check_constraint(
        check, "report_outputs", sa.or_(table.c.access_state != "purged", cleared)
    )


def downgrade() -> None:
    raise RuntimeError("개인 출력이 없는 복제본을 복원하세요.")
