"""Separate company template versions from the public and personal catalogs."""

import sqlalchemy as sa
from alembic import op

from app.platform.database.schema import metadata

revision = "0033_poc_company_templates"
down_revision = "0032_poc_company_recordings"
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    inspector = sa.inspect(connection)
    templates = metadata.tables["report_templates"]
    if "owner_company_id" not in {
        column["name"] for column in inspector.get_columns(templates.name)
    }:
        field = templates.c.owner_company_id
        op.add_column(templates.name, sa.Column(field.name, field.type))
        op.create_foreign_key(
            "fk_report_templates_owner_company_id",
            templates.name,
            "companies",
            [field.name],
            ["id"],
            ondelete="RESTRICT",
        )
        op.create_index(
            "ix_report_templates_owner_company_id", templates.name, [field.name]
        )
        op.create_check_constraint(
            "ck_report_templates_0",
            templates.name,
            "owner_id IS NULL OR owner_company_id IS NULL",
        )
        op.drop_index("uq_report_templates_public_version", table_name=templates.name)
        for index in templates.indexes:
            if index.name in {
                "uq_report_templates_public_version",
                "uq_report_templates_company_version",
            }:
                index.create(connection)
    drafts = metadata.tables["template_registration_drafts"]
    field = drafts.c.validated_authz_revision
    if field.name not in {
        column["name"] for column in inspector.get_columns(drafts.name)
    }:
        op.add_column(drafts.name, sa.Column(field.name, field.type))


def downgrade() -> None:
    raise RuntimeError("회사 양식 등록 전 저장한 복제본으로 복원하세요.")
