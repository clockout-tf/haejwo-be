"""Connect personal template originals to owner-controlled file references."""

import sqlalchemy as sa
from alembic import op

revision = "0015_personal_template_files"
down_revision = "0014_report_template_ownership"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    upload_check = next(
        item
        for item in inspector.get_check_constraints("upload_reservations")
        if item["name"] == "ck_upload_reservations_0"
    )
    if "'template'" not in upload_check["sqltext"]:
        op.drop_constraint(
            "ck_upload_reservations_0", "upload_reservations", type_="check"
        )
        op.create_check_constraint(
            "ck_upload_reservations_0",
            "upload_reservations",
            "purpose IN ('input','backup','pc_result','template')",
        )
    columns = {item["name"] for item in inspector.get_columns("report_template_assets")}
    if "file_ref_id" not in columns:
        op.add_column(
            "report_template_assets", sa.Column("file_ref_id", sa.Uuid(as_uuid=False))
        )
        op.create_foreign_key(
            "fk_report_template_assets_file_ref_id",
            "report_template_assets",
            "file_refs",
            ["file_ref_id"],
            ["id"],
            ondelete="RESTRICT",
        )
        op.create_unique_constraint(
            "report_template_assets_file_ref_id_key",
            "report_template_assets",
            ["file_ref_id"],
        )
        op.create_index(
            "ix_report_template_assets_file_ref_id",
            "report_template_assets",
            ["file_ref_id"],
        )
        op.alter_column(
            "report_template_assets",
            "object_key",
            existing_type=sa.Text(),
            nullable=True,
        )
        op.drop_constraint(
            "ck_report_template_assets_1", "report_template_assets", type_="check"
        )
        op.create_check_constraint(
            "ck_report_template_assets_1",
            "report_template_assets",
            "(object_key IS NULL OR length(object_key) > 0) AND length(filename) > 0 "
            "AND length(media_type) > 0",
        )
        op.create_check_constraint(
            "ck_report_template_assets_5",
            "report_template_assets",
            "(object_key IS NOT NULL) <> (file_ref_id IS NOT NULL)",
        )


def downgrade() -> None:
    raise RuntimeError(
        "개인 양식 원본 관계 마이그레이션은 자동으로 되돌릴 수 없습니다."
    )
