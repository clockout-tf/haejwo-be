"""서비스 운영 권한과 개인별 AI 시도 귀속을 추가한다."""

import sqlalchemy as sa
from alembic import op

from app.platform.database.schema import metadata

revision = "0013_service_operator_grants"
down_revision = "0012_document_tracking_success"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    metadata.tables["service_operator_grants"].create(bind=bind, checkfirst=True)
    columns = {col["name"] for col in sa.inspect(bind).get_columns("job_attempts")}
    if "usage_user_id" not in columns:
        op.add_column(
            "job_attempts", sa.Column("usage_user_id", sa.Uuid(as_uuid=False))
        )
        op.create_foreign_key(
            "fk_job_attempts_usage_user_id",
            "job_attempts",
            "users",
            ["usage_user_id"],
            ["id"],
            ondelete="RESTRICT",
        )
    indexes = {index["name"] for index in sa.inspect(bind).get_indexes("job_attempts")}
    if "ix_job_attempts_usage_user_id" not in indexes:
        op.create_index(
            "ix_job_attempts_usage_user_id", "job_attempts", ["usage_user_id"]
        )
    bind.execute(
        sa.text(
            "UPDATE job_attempts AS a SET usage_user_id = j.owner_id "
            "FROM jobs AS j WHERE a.job_id = j.id "
            "AND (j.kind IN ('generate_report', 'check_report') "
            "OR a.usage_state IS NOT NULL) "
            "AND a.usage_user_id IS NULL AND j.owner_id IS NOT NULL"
        )
    )


def downgrade() -> None:
    raise RuntimeError("서비스 운영 권한 마이그레이션은 자동으로 되돌릴 수 없습니다.")
