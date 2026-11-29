"""Non-authoritative request/trace metadata; purge with the Job."""

import sqlalchemy as sa
from alembic import context, op
from sqlalchemy.schema import AddConstraint

from app.platform.database.schema import metadata

revision = "0009_job_trace_context"
down_revision = "0008_blob_identity"
branch_labels = None
depends_on = None


def upgrade():
    dialect = op.get_context().dialect
    if dialect.name == "postgresql":
        op.execute("ALTER TABLE jobs ADD COLUMN IF NOT EXISTS request_id UUID")
        op.execute("ALTER TABLE jobs ADD COLUMN IF NOT EXISTS traceparent TEXT")
        # Include the nullable correlation fields in the preexisting minimum-row
        # check, without rewriting any historical business rows.
        op.execute("ALTER TABLE jobs DROP CONSTRAINT IF EXISTS ck7_jobs_minimum")
        check = next(
            c
            for c in metadata.tables["jobs"].constraints
            if c.name == "ck7_jobs_minimum"
        )
        op.execute(sa.text(str(AddConstraint(check).compile(dialect=dialect))))
    elif dialect.name == "sqlite" and not context.is_offline_mode():
        columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("jobs")}
        if not {"request_id", "traceparent"} <= columns:
            raise RuntimeError(
                "Use a new isolated SQLite test database; no automatic rebuild."
            )
    else:
        raise RuntimeError("Unsupported migration dialect")


def downgrade():
    raise RuntimeError("Job correlation migration is forward-only.")
