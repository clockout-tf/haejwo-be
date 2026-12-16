"""Preserve company run stage while assignment is paused."""

import sqlalchemy as sa
from alembic import op

from app.platform.database.schema import metadata

revision = "0041_company_run_resume"
down_revision = "0040_flow_verification_metadata"
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    columns = {
        column["name"] for column in sa.inspect(connection).get_columns("workflow_runs")
    }
    fields = {
        "resume_status": sa.Text(),
        "resume_blocked_stage": sa.Text(),
        "resume_slot_held": sa.Boolean(),
    }
    for name, kind in fields.items():
        if name not in columns:
            op.add_column("workflow_runs", sa.Column(name, kind, nullable=True))

    for name in ("workflows", "workflow_runs"):
        columns = {
            column["name"] for column in sa.inspect(connection).get_columns(name)
        }
        table = metadata.tables[name]
        cleared = sa.and_(
            *(
                table.c[column].is_(None)
                for column in table.c.keys()
                if column in columns
                if column not in {"id", "created_at", "expires_at", "access_state"}
            )
        )
        minimum = sa.or_(table.c.access_state != "purged", cleared)
        constraint = f"ck7_{name}_minimum"
        op.drop_constraint(constraint, name, type_="check")
        op.create_check_constraint(constraint, name, minimum)


def downgrade() -> None:
    connection = op.get_bind()
    columns = {
        column["name"] for column in sa.inspect(connection).get_columns("workflow_runs")
    }
    for name in ("resume_slot_held", "resume_blocked_stage", "resume_status"):
        if name in columns:
            op.drop_column("workflow_runs", name)
