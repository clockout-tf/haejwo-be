"""Repair the resume minimum check on databases already at revision 0041."""

import sqlalchemy as sa
from alembic import op

revision = "0042_resume_minimum_check"
down_revision = "0041_company_run_resume"
branch_labels = None
depends_on = None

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


def _replace_minimum_check(condition: str) -> None:
    present = {
        check["name"]
        for check in sa.inspect(op.get_bind()).get_check_constraints("workflow_runs")
    }
    if "ck7_workflow_runs_minimum" in present:
        op.drop_constraint("ck7_workflow_runs_minimum", "workflow_runs", type_="check")
    op.create_check_constraint("ck7_workflow_runs_minimum", "workflow_runs", condition)


def upgrade() -> None:
    # 0041 was already deployed without refreshing this constraint. Repair it
    # here so both pre-existing and newly installed databases converge.
    _replace_minimum_check(RESUME_MINIMUM_CHECK)


def downgrade() -> None:
    _replace_minimum_check(BASE_MINIMUM_CHECK)
