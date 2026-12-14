"""Add versioned personal template registration drafts and original assets."""

import sqlalchemy as sa
from alembic import op

from app.platform.database.schema import metadata

revision = "0024_poc_template_registration"
down_revision = "0023_poc_personal_exports"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    metadata.tables["template_registration_drafts"].create(bind, checkfirst=True)
    asset = "report_template_assets"
    columns = {col["name"] for col in sa.inspect(bind).get_columns(asset)}
    if "asset_key" not in columns:
        op.add_column(
            asset,
            sa.Column(
                "asset_key", sa.Text(), server_default="original", nullable=False
            ),
        )
    for table_name, positions in ((asset, (0, 2)), ("upload_reservations", (0,))):
        checks = {
            constraint.name: str(constraint.sqltext)
            for constraint in metadata.tables[table_name].constraints
            if isinstance(constraint, sa.CheckConstraint)
        }
        for pos in positions:
            name = f"ck_{table_name}_{pos}"
            op.drop_constraint(name, table_name, type_="check")
            op.create_check_constraint(name, table_name, checks[name])


def downgrade() -> None:
    raise RuntimeError("개인 양식 등록 이전의 복제본으로 복원하세요.")
