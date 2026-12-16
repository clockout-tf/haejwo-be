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

    table = sa.Table("workflow_runs", sa.MetaData(), autoload_with=connection)
    minimum_fields = {"id", "created_at", "expires_at", "access_state"}
    cleared = sa.and_(
        *(
            table.c[column.name].is_(None)
            for column in metadata.tables["workflow_runs"].c
            if column.name in table.c and column.name not in minimum_fields
        )
    )
    minimum_check = sa.or_(table.c.access_state != "purged", cleared)
    present = {
        check["name"]
        for check in sa.inspect(connection).get_check_constraints("workflow_runs")
    }
    if "ck7_workflow_runs_minimum" in present:
        op.drop_constraint("ck7_workflow_runs_minimum", "workflow_runs", type_="check")
    op.create_check_constraint(
        "ck7_workflow_runs_minimum",
        "workflow_runs",
        str(
            minimum_check.compile(
                dialect=connection.dialect,
                compile_kwargs={"literal_binds": True},
            )
        ),
    )


def downgrade() -> None:
    connection = op.get_bind()
    columns = {
        column["name"] for column in sa.inspect(connection).get_columns("workflow_runs")
    }
    for name in ("resume_slot_held", "resume_blocked_stage", "resume_status"):
        if name in columns:
            op.drop_column("workflow_runs", name)
