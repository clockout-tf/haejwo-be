"""Preserve company run stage while assignment is paused."""

import sqlalchemy as sa
from alembic import op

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


def downgrade() -> None:
    connection = op.get_bind()
    columns = {
        column["name"] for column in sa.inspect(connection).get_columns("workflow_runs")
    }
    for name in ("resume_slot_held", "resume_blocked_stage", "resume_status"):
        if name in columns:
            op.drop_column("workflow_runs", name)
