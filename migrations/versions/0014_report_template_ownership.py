"""Add owner-scoped report templates and immutable asset references."""

import sqlalchemy as sa
from alembic import op

revision = "0014_report_template_ownership"
down_revision = "0013_service_operator_grants"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    columns = {column["name"] for column in inspector.get_columns("report_templates")}
    if "owner_id" not in columns:
        op.add_column("report_templates", sa.Column("owner_id", sa.Uuid(as_uuid=False)))

    inspector = sa.inspect(bind)
    foreign_keys = {
        foreign_key["name"]
        for foreign_key in inspector.get_foreign_keys("report_templates")
    }
    if "fk_report_templates_owner_id" not in foreign_keys:
        op.create_foreign_key(
            "fk_report_templates_owner_id",
            "report_templates",
            "users",
            ["owner_id"],
            ["id"],
            ondelete="RESTRICT",
        )

    for constraint in sa.inspect(bind).get_unique_constraints("report_templates"):
        if set(constraint["column_names"]) == {"template_key", "version"}:
            op.drop_constraint(constraint["name"], "report_templates", type_="unique")

    indexes = {
        index["name"] for index in sa.inspect(bind).get_indexes("report_templates")
    }
    if "ix_report_templates_owner_id" not in indexes:
        op.create_index(
            "ix_report_templates_owner_id", "report_templates", ["owner_id"]
        )
    if "uq_report_templates_public_version" not in indexes:
        op.create_index(
            "uq_report_templates_public_version",
            "report_templates",
            ["template_key", "version"],
            unique=True,
            postgresql_where=sa.text("owner_id IS NULL"),
            sqlite_where=sa.text("owner_id IS NULL"),
        )
    if "uq_report_templates_owner_version" not in indexes:
        op.create_index(
            "uq_report_templates_owner_version",
            "report_templates",
            ["owner_id", "template_key", "version"],
            unique=True,
            postgresql_where=sa.text("owner_id IS NOT NULL"),
            sqlite_where=sa.text("owner_id IS NOT NULL"),
        )

    if "report_template_assets" not in sa.inspect(bind).get_table_names():
        op.create_table(
            "report_template_assets",
            sa.Column("id", sa.Uuid(as_uuid=False), nullable=False),
            sa.Column("template_id", sa.Uuid(as_uuid=False), nullable=False),
            sa.Column("asset_role", sa.Text(), nullable=False),
            sa.Column("object_key", sa.Text(), nullable=False),
            sa.Column("filename", sa.Text(), nullable=False),
            sa.Column("media_type", sa.Text(), nullable=False),
            sa.Column("sha256", sa.Text(), nullable=False),
            sa.Column("size_bytes", sa.BigInteger(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.CheckConstraint(
                "asset_role IN ('markdown','docx')", name="ck_report_template_assets_0"
            ),
            sa.CheckConstraint(
                "length(object_key) > 0 AND length(filename) > 0 "
                "AND length(media_type) > 0",
                name="ck_report_template_assets_1",
            ),
            sa.CheckConstraint(
                "(asset_role = 'markdown' AND media_type = 'text/markdown') OR "
                "(asset_role = 'docx' AND media_type = "
                "'application/vnd.openxmlformats-officedocument.wordprocessingml.document')",
                name="ck_report_template_assets_2",
            ),
            sa.CheckConstraint(
                "sha256 ~ '^[0-9a-f]{64}$'", name="ck_report_template_assets_3"
            ),
            sa.CheckConstraint("size_bytes > 0", name="ck_report_template_assets_4"),
            sa.ForeignKeyConstraint(
                ["template_id"],
                ["report_templates.id"],
                name="fk_report_template_assets_template_id",
                ondelete="RESTRICT",
            ),
            sa.PrimaryKeyConstraint("id", name="pk_report_template_assets"),
            sa.UniqueConstraint(
                "object_key", name="uq_report_template_assets_object_key"
            ),
            sa.UniqueConstraint(
                "template_id",
                "asset_role",
                name="uq_report_template_assets_template_id",
            ),
        )
        op.create_index(
            "ix_report_template_assets_template_id",
            "report_template_assets",
            ["template_id"],
        )


def downgrade() -> None:
    raise RuntimeError(
        "양식 소유권 및 원본 파일 관계 마이그레이션은 자동으로 되돌릴 수 없습니다."
    )
