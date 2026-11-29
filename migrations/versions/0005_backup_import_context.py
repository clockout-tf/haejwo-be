"""Reference-only backup import idempotency outcomes."""

import sqlalchemy as sa
from alembic import op

revision = "0005_backup_import_context"
down_revision = "0004_credential_revocations"
branch_labels = None
depends_on = None


def upgrade():
    # 0001 uses current metadata when installing a fresh database.
    bind = op.get_bind()
    if not op.get_context().as_sql and "result_context" in {
        column["name"] for column in sa.inspect(bind).get_columns("command_keys")
    }:
        return
    if op.get_context().dialect.name == "postgresql":
        op.execute(
            "ALTER TABLE command_keys ADD COLUMN IF NOT EXISTS result_context JSONB"
        )
    else:
        op.add_column(
            "command_keys", sa.Column("result_context", sa.JSON(), nullable=True)
        )


def downgrade():
    raise RuntimeError("백업 재등록의 멱등 결과 참조를 자동 삭제하지 않습니다.")
