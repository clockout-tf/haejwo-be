"""Preserve company run stage while assignment is paused."""

import sqlalchemy as sa
from alembic import op

BASE_MINIMUM_CHECK = (
    "access_state <> 'purged' OR "
    "(workflow_id IS NULL AND owner_id IS NULL AND kind IS NULL "
    "AND status IS NULL AND template_id IS NULL "
    "AND settings_snapshot IS NULL AND period_start IS NULL "
    "AND period_end IS NULL AND deadline_at IS NULL "
    "AND queue_at IS NULL AND queue_order IS NULL "
    "AND blocked_stage IS NULL AND input_selection_closed_at IS NULL "
    "AND state_version IS NULL AND selection_finalized_at IS NULL "
    "AND generation_input_snapshot IS NULL AND work_context IS NULL "
    "AND completion_policy IS NULL AND scope_values IS NULL "
    "AND owner_kind IS NULL AND owner_company_id IS NULL "
    "AND assignee_user_id IS NULL AND assignment_epoch IS NULL)"
)
RESUME_MINIMUM_CHECK = (
    "access_state <> 'purged' OR "
    "(workflow_id IS NULL AND owner_id IS NULL AND kind IS NULL "
    "AND status IS NULL AND template_id IS NULL "
    "AND settings_snapshot IS NULL AND period_start IS NULL "
    "AND period_end IS NULL AND deadline_at IS NULL "
    "AND queue_at IS NULL AND queue_order IS NULL "
    "AND blocked_stage IS NULL AND input_selection_closed_at IS NULL "
    "AND state_version IS NULL AND selection_finalized_at IS NULL "
    "AND generation_input_snapshot IS NULL AND work_context IS NULL "
    "AND completion_policy IS NULL AND scope_values IS NULL "
    "AND owner_kind IS NULL AND owner_company_id IS NULL "
    "AND assignee_user_id IS NULL AND assignment_epoch IS NULL "
    "AND resume_status IS NULL AND resume_blocked_stage IS NULL "
    "AND resume_slot_held IS NULL)"
)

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

    # Revision 0041's complete workflow_runs column set, including the three
    # resume fields added above. Do not derive historical DDL from current ERD.
    present = {
        check["name"]
        for check in sa.inspect(connection).get_check_constraints("workflow_runs")
    }
    if "ck7_workflow_runs_minimum" in present:
        op.drop_constraint("ck7_workflow_runs_minimum", "workflow_runs", type_="check")
    op.create_check_constraint(
        "ck7_workflow_runs_minimum",
        "workflow_runs",
        RESUME_MINIMUM_CHECK,
    )


def downgrade() -> None:
    connection = op.get_bind()
    present = {
        check["name"]
        for check in sa.inspect(connection).get_check_constraints("workflow_runs")
    }
    if "ck7_workflow_runs_minimum" in present:
        op.drop_constraint("ck7_workflow_runs_minimum", "workflow_runs", type_="check")
    columns = {
        column["name"] for column in sa.inspect(connection).get_columns("workflow_runs")
    }
    for name in ("resume_slot_held", "resume_blocked_stage", "resume_status"):
        if name in columns:
            op.drop_column("workflow_runs", name)
    op.create_check_constraint(
        "ck7_workflow_runs_minimum",
        "workflow_runs",
        BASE_MINIMUM_CHECK,
    )
