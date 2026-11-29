"""ERD 요청 경고 종류와 증빙 판정 열거형 무결성."""

import sqlalchemy as sa
from alembic import context, op
from sqlalchemy.schema import AddConstraint

from app.platform.database.schema import ADDITIONAL_CHECKS, metadata

revision = "0006_gate_a_integrity"
down_revision = "0005_backup_import_context"
branch_labels = None
depends_on = None


def upgrade() -> None:
    dialect = op.get_context().dialect
    for name in ADDITIONAL_CHECKS:
        table = metadata.tables[name]
        checks = [
            c for c in table.constraints if c.name and c.name.startswith("ck_gate_a_")
        ]
        if dialect.name == "postgresql":
            for check in checks:
                ddl = str(AddConstraint(check).compile(dialect=dialect))
                op.execute(
                    sa.text(
                        f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_constraint "
                        f"WHERE conrelid = '{name}'::regclass "
                        f"AND conname = '{check.name}') "
                        f"THEN {ddl}; END IF; END $$"
                    )
                )
        elif dialect.name == "sqlite" and not context.is_offline_mode():
            known = {
                x["name"] for x in sa.inspect(op.get_bind()).get_check_constraints(name)
            }
            if any(c.name not in known for c in checks):
                raise RuntimeError(
                    "기존 SQLite DB를 자동 재구축하지 않습니다. 격리 신규 시험 DB를 사용하세요."
                )
        else:
            raise RuntimeError("Unsupported migration dialect")


def downgrade() -> None:
    raise RuntimeError("무결성 제약은 forward-only입니다.")
