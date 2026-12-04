"""Preserve a reselected template for pending schedule occurrences."""

import sqlalchemy as sa
from alembic import op

revision = "0018_pending_template_choice"
down_revision = "0017_personal_template_files"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    occurrence_columns = {
        item["name"] for item in inspector.get_columns("schedule_occurrences")
    }
    if "template_override_id" not in occurrence_columns:
        op.add_column(
            "schedule_occurrences",
            sa.Column("template_override_id", sa.Uuid(as_uuid=False), nullable=True),
        )
        op.create_foreign_key(
            "fk_schedule_occurrences_template_override_id",
            "schedule_occurrences",
            "report_templates",
            ["template_override_id"],
            ["id"],
            ondelete="SET NULL",
        )
        op.create_index(
            "ix_schedule_occurrences_template_override_id",
            "schedule_occurrences",
            ["template_override_id"],
        )
    if "template_override_missing" not in occurrence_columns:
        op.add_column(
            "schedule_occurrences",
            sa.Column(
                "template_override_missing",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
        )

    checks = {
        item["name"]
        for item in inspector.get_check_constraints("report_template_assets")
    }
    if "ck_report_template_assets_5" in checks:
        op.drop_constraint(
            "ck_report_template_assets_5", "report_template_assets", type_="check"
        )
    op.create_check_constraint(
        "ck_report_template_assets_5",
        "report_template_assets",
        "object_key IS NULL OR file_ref_id IS NULL",
    )
    for constraint in inspector.get_unique_constraints("report_template_assets"):
        if constraint["column_names"] == ["object_key"]:
            op.drop_constraint(
                constraint["name"], "report_template_assets", type_="unique"
            )
    indexes = {item["name"] for item in inspector.get_indexes("report_template_assets")}
    if "uq_report_template_assets_object_key" not in indexes:
        op.create_index(
            "uq_report_template_assets_object_key",
            "report_template_assets",
            ["object_key"],
            unique=True,
            postgresql_where=sa.text("object_key IS NOT NULL"),
        )


def downgrade() -> None:
    raise RuntimeError("예약 회차의 양식 선택은 자동으로 되돌릴 수 없습니다.")
