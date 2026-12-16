"""Add the local PoC company registry and personal finalization table."""

import sqlalchemy as sa
from alembic import op

from app.platform.database.schema import metadata

revision = "0020_poc_company_registry"
down_revision = "0019_workflow_preference_index"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    for name in (
        "companies",
        "company_memberships",
        "company_storage_usage",
        "personal_finalizations",
    ):
        metadata.tables[name].create(bind=bind, checkfirst=True)
    columns = {row["name"] for row in sa.inspect(bind).get_columns("organizations")}
    if "company_id" not in columns:
        op.add_column(
            "organizations",
            sa.Column("company_id", sa.Uuid(as_uuid=False), nullable=True),
        )
        op.create_foreign_key(
            "fk_organizations_company_id",
            "organizations",
            "companies",
            ["company_id"],
            ["id"],
            ondelete="RESTRICT",
        )
        op.create_index("ix_organizations_company_id", "organizations", ["company_id"])

    audit_table = "service_operator_audit_events"
    checks = {
        check.name: str(check.sqltext)
        for check in metadata.tables[audit_table].constraints
        if isinstance(check, sa.CheckConstraint)
    }
    for name in (f"ck_{audit_table}_2", f"ck_{audit_table}_3"):
        op.drop_constraint(name, audit_table, type_="check")
        op.create_check_constraint(name, audit_table, checks[name])


def downgrade() -> None:
    raise RuntimeError(
        "회사 및 개인 확정 데이터를 보존하는 복제본 복원 절차를 사용하세요."
    )
