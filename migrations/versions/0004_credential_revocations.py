"""Durable provider revocation independent of deleted accounts."""

from alembic import op
from sqlalchemy.schema import CreateIndex, CreateTable

from app.platform.database.schema import metadata

revision = "0004_credential_revocations"
down_revision = "0003_gate_a_contract"
branch_labels = None
depends_on = None


def upgrade():
    table = metadata.tables["credential_revocations"]
    if op.get_context().dialect.name == "postgresql":
        op.execute(CreateTable(table, if_not_exists=True))
        for index in sorted(table.indexes, key=lambda item: item.name):
            op.execute(CreateIndex(index, if_not_exists=True))
    else:
        table.create(op.get_bind(), checkfirst=True)


def downgrade():
    raise RuntimeError("보호된 폐기 대기 상태의 자동 삭제는 허용하지 않습니다.")
