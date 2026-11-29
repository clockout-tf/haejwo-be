"""Gate A: staged 물리 삭제 예약 및 추가 계약."""

import sqlalchemy as sa
from alembic import context, op

from app.platform.database.schema import metadata

revision = "0003_gate_a_contract"
down_revision = "0002_seventh_constraints"
branch_labels = None
depends_on = None


def upgrade():
    dialect = op.get_context().dialect.name
    if dialect == "postgresql":
        op.execute(
            sa.text(
                "CREATE TABLE IF NOT EXISTS pending_object_deletions ("
                "object_key text PRIMARY KEY, created_at timestamptz NOT NULL)"
            )
        )
        op.execute(
            sa.text(
                "ALTER TABLE absence_periods ADD COLUMN IF NOT EXISTS absence_type "
                "text NOT NULL DEFAULT 'unspecified'"
            )
        )
        op.execute(
            sa.text(
                "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_constraint "
                "WHERE conrelid='absence_periods'::regclass "
                "AND conname='ck_absence_periods_1') THEN ALTER TABLE "
                "absence_periods ADD CONSTRAINT ck_absence_periods_1 CHECK "
                "(absence_type IN ('vacation','annual_leave','monthly_leave',"
                "'half_day','unspecified')); END IF; END $$"
            )
        )
    elif dialect == "sqlite" and not context.is_offline_mode():
        bind = op.get_bind()
        metadata.tables["pending_object_deletions"].create(bind, checkfirst=True)
        if "absence_type" not in {
            c["name"] for c in sa.inspect(bind).get_columns("absence_periods")
        }:
            op.execute(
                sa.text(
                    "ALTER TABLE absence_periods ADD COLUMN absence_type "
                    "text NOT NULL DEFAULT 'unspecified' CHECK (absence_type IN "
                    "('vacation','annual_leave','monthly_leave','half_day',"
                    "'unspecified'))"
                )
            )
    else:
        raise RuntimeError("Unsupported migration dialect")


def downgrade():
    raise RuntimeError("삭제 예약을 잃는 자동 downgrade는 허용하지 않습니다.")
