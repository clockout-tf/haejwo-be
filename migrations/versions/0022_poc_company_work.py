"""Allow company-owned workflows and runs without a user owner."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0022_poc_company_work"
down_revision = "0021_poc_completion_policy"
branch_labels = None
depends_on = None


def upgrade() -> None:
    connection = op.get_bind()
    # These columns are fixed at revision 0022. Keep this DDL independent of
    # current application metadata so a future ERD change cannot rewrite history.
    checks = {
        "workflows": {
            "ck7_workflows_minimum": (
                "access_state <> 'purged' OR "
                "(owner_id IS NULL AND start_key IS NULL AND occurrence_id IS NULL "
                "AND owner_kind IS NULL AND owner_company_id IS NULL "
                "AND work_context IS NULL AND assignee_user_id IS NULL "
                "AND created_by IS NULL)"
            ),
            "ck7_workflows_required": (
                "access_state <> 'active' OR start_key IS NOT NULL"
            ),
            "ck_workflows_owner_scope": (
                "access_state <> 'active' OR "
                "((owner_id IS NOT NULL AND owner_company_id IS NULL AND "
                "(owner_kind IS NULL OR owner_kind = 'user')) OR "
                "(owner_id IS NULL AND owner_company_id IS NOT NULL "
                "AND owner_kind IS NOT NULL AND owner_kind = 'company'))"
            ),
        },
        "workflow_runs": {
            "ck7_workflow_runs_minimum": (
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
            ),
            "ck7_workflow_runs_required": (
                "access_state <> 'active' OR "
                "(workflow_id IS NOT NULL AND kind IS NOT NULL "
                "AND status IS NOT NULL AND settings_snapshot IS NOT NULL "
                "AND period_start IS NOT NULL AND period_end IS NOT NULL "
                "AND state_version IS NOT NULL)"
            ),
            "ck_workflow_runs_owner_scope": (
                "access_state <> 'active' OR "
                "((owner_id IS NOT NULL AND owner_company_id IS NULL AND "
                "(owner_kind IS NULL OR owner_kind = 'user')) OR "
                "(owner_id IS NULL AND owner_company_id IS NOT NULL "
                "AND owner_kind IS NOT NULL AND owner_kind = 'company'))"
            ),
        },
    }
    for name in ("workflows", "workflow_runs"):
        columns = {col["name"] for col in sa.inspect(connection).get_columns(name)}
        fields = {
            "owner_kind": (sa.Text(), None, None),
            "owner_company_id": (sa.Uuid(as_uuid=False), "companies", "RESTRICT"),
            "assignee_user_id": (sa.Uuid(as_uuid=False), "users", "SET NULL"),
        }
        if name == "workflows":
            fields["work_context"] = (JSONB(), None, None)
            fields["created_by"] = (sa.Uuid(as_uuid=False), "users", "SET NULL")
        else:
            fields["assignment_epoch"] = (sa.BigInteger(), None, None)
        for field, (kind, parent, action) in fields.items():
            if field in columns:
                continue
            op.add_column(name, sa.Column(field, kind, nullable=True))
            if parent:
                op.create_foreign_key(
                    f"fk_{name}_{field}", name, parent, [field], ["id"], ondelete=action
                )
                op.create_index(f"ix_{name}_{field}", name, [field])
        connection.exec_driver_sql(
            f"UPDATE {name} SET owner_kind = 'user' "
            "WHERE owner_id IS NOT NULL AND owner_kind IS NULL"
        )
        present = {
            check["name"]
            for check in sa.inspect(connection).get_check_constraints(name)
        }
        for key, condition in checks[name].items():
            if key in present:
                op.drop_constraint(key, name, type_="check")
            op.create_check_constraint(key, name, condition)


def downgrade() -> None:
    raise RuntimeError("회사 업무를 생성하기 전 복제본으로 복원하세요.")
