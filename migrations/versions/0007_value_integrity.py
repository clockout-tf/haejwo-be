"""Validate usage/reservation conditions without modifying existing data."""

import sqlalchemy as sa
from alembic import context, op
from sqlalchemy.schema import AddConstraint

from app.platform.database.schema import VALUE_CHECKS, metadata

revision = "0007_value_integrity"
down_revision = "0006_gate_a_integrity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    dialect = op.get_context().dialect
    for name in VALUE_CHECKS:
        table = metadata.tables[name]
        checks = sorted(
            (c for c in table.constraints if c.name and c.name.startswith("ck8_")),
            key=lambda c: c.name,
        )
        if dialect.name == "postgresql":
            for check in checks:
                ddl = str(AddConstraint(check).compile(dialect=dialect))
                # CHECK validation by ALTER TABLE is atomic, including existing rows.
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
                    "기존 SQLite DB는 자동 재구축하지 않습니다. 신규 격리 DB를 사용하세요."
                )
        else:
            raise RuntimeError("Unsupported migration dialect")


def downgrade() -> None:
    raise RuntimeError("Integrity constraints are forward-only.")
