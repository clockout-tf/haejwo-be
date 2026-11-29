"""ERD v1.4 조건부 무결성 보강. 기존 행의 내용은 자동 수정하지 않는다."""

import sqlalchemy as sa
from alembic import context, op
from sqlalchemy.schema import AddConstraint, CreateIndex

from app.platform.database.schema import metadata

revision = "0002_seventh_constraints"
down_revision = "0001_erd"
branch_labels = None
depends_on = None


def upgrade() -> None:
    dialect = op.get_context().dialect
    offline = context.is_offline_mode()
    bind = None if offline else op.get_bind()
    for table in metadata.tables.values():
        checks = [c for c in table.constraints if c.name and c.name.startswith("ck7_")]
        indexes = [i for i in table.indexes if i.name.startswith(("ix7_", "uq7_"))]
        if dialect.name == "postgresql":
            # 0001 historically imports current metadata, so fresh databases
            # may already have these checks. Existing installations may not.
            for check in checks:
                ddl = str(AddConstraint(check).compile(dialect=dialect))
                op.execute(
                    sa.text(
                        "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_constraint "
                        f"WHERE conrelid = '{table.name}'::regclass "
                        f"AND conname = '{check.name}') THEN {ddl}; END IF; END $$"
                    )
                )
            for index in indexes:
                op.execute(
                    sa.text(
                        str(
                            CreateIndex(index, if_not_exists=True).compile(
                                dialect=dialect
                            )
                        )
                    )
                )
        elif dialect.name == "sqlite":
            if offline:
                raise RuntimeError(
                    "SQLite offline upgrade is not supported; create an isolated "
                    "test DB."
                )
            known = {
                x["name"] for x in sa.inspect(bind).get_check_constraints(table.name)
            }
            missing = [c for c in checks if c.name not in known]
            if missing:
                # No table rebuild / implicit data loss on an existing SQLite DB.
                raise RuntimeError(
                    "SQLite is a disposable test profile. Use a new isolated DB; "
                    "PostgreSQL supports in-place upgrade."
                )
            for index in indexes:
                index.create(bind, checkfirst=True)
        else:
            raise RuntimeError("Unsupported migration dialect")


def downgrade() -> None:
    raise RuntimeError(
        "Integrity constraints are forward-only; restore an explicitly approved "
        "backup for rollback."
    )
