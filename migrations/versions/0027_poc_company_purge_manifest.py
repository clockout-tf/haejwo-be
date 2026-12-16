"""Persist resumable company physical cleanup targets."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0027_poc_company_purge_manifest"
down_revision = "0026_poc_company_documents"
branch_labels = None
depends_on = None


def upgrade() -> None:
    columns = sa.inspect(op.get_bind()).get_columns("company_purge_tasks")
    if not any(column["name"] == "purge_manifest" for column in columns):
        op.add_column("company_purge_tasks", sa.Column("purge_manifest", JSONB()))


def downgrade() -> None:
    raise RuntimeError("회사 정리 실행 전 만든 격리 스냅샷으로 복원하세요.")
