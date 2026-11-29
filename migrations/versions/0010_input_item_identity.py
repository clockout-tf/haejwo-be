"""Validate stable input identity without requiring nullable FK targets."""

import sqlalchemy as sa
from alembic import context, op
from sqlalchemy.schema import AddConstraint

from app.platform.database.schema import metadata

revision = "0010_input_item_identity"
down_revision = "0009_job_trace_context"
branch_labels = None
depends_on = None


def upgrade() -> None:
    dialect = op.get_context().dialect
    table = metadata.tables["input_items"]
    check = next(
        constraint
        for constraint in table.constraints
        if constraint.name == "ck_gate_a_input_items_identity"
    )
    ddl = str(AddConstraint(check).compile(dialect=dialect))
    if dialect.name == "postgresql":
        if context.is_offline_mode():
            op.execute(
                sa.text(
                    "DO $$ BEGIN IF EXISTS (SELECT 1 FROM input_items WHERE NOT ("
                    f"{check.sqltext})) THEN RAISE EXCEPTION "
                    "'input_items identity preflight failed'; END IF; END $$"
                )
            )
            op.execute(
                sa.text(
                    "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_constraint "
                    "WHERE conrelid = 'input_items'::regclass "
                    f"AND conname = '{check.name}') THEN {ddl}; END IF; END $$"
                )
            )
            return
        bind = op.get_bind()
        invalid = bind.execute(
            sa.text(f"SELECT count(*) FROM input_items WHERE NOT ({check.sqltext})")
        ).scalar_one()
        if invalid:
            raise RuntimeError(
                f"input_items has {invalid} rows incompatible with the identity check"
            )
        exists = bind.execute(
            sa.text(
                "SELECT 1 FROM pg_constraint WHERE conrelid = "
                "'input_items'::regclass AND conname = :name"
            ),
            {"name": check.name},
        ).first()
        if not exists:
            op.execute(sa.text(ddl))
    elif dialect.name == "sqlite" and not context.is_offline_mode():
        known = {
            item["name"]
            for item in sa.inspect(op.get_bind()).get_check_constraints("input_items")
        }
        if check.name not in known:
            raise RuntimeError(
                "기존 SQLite DB는 자동 재구축하지 않습니다. 신규 격리 DB를 사용하세요."
            )
    else:
        raise RuntimeError("Unsupported migration dialect")


def downgrade() -> None:
    raise RuntimeError("Input identity constraint is forward-only.")
