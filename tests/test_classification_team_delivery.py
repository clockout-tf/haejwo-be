"""독립 조직 L2 전달은 기존 보고서 ACL과 팀 경계를 함께 확인한다."""

import pytest

from app.core.exceptions import AppError
from app.modules.classification import authorize_delivery_boundary, initialize_policy
from app.modules.report.service import report_access
from app.platform.database.store import UnitOfWork
from tests.test_classification_team_context import _set_team_context

pytest_plugins = ["tests.test_input_readiness"]


def test_독립팀_배정검토자는_기존보고서_acl과_활성소속으로_l2전달을_받는다(
    input_case,
):
    case = input_case
    owner_id = case["ids"]["author"]
    reviewer_id = case["ids"]["reviewer"]
    team_id = _set_team_context(case)

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        work = u.get("workflows", case["workflow"]["id"])
        report = u.add(
            "reports",
            workflow_id=work["id"],
            owner_id=owner_id,
            owner_kind="user",
            owner_company_id=None,
            work_context={"kind": "team", "org_id": team_id},
            latest_revision_id=None,
            known_max_version=1,
            state_version=1,
        )
        initialize_policy(u, "report", report["id"], "L2", owner_id)
        u.add(
            "review_assignments",
            workflow_id=work["id"],
            reviewer_id=reviewer_id,
            assigned_by=owner_id,
            assigned_at=u.timestamp,
        )

        def recipient_can_read(user_id):
            assignment = u.one(
                "review_assignments",
                workflow_id=work["id"],
                reviewer_id=user_id,
            )
            report_access(
                u,
                report["id"],
                user_id,
                reviewer_assigned=assignment is not None,
            )
            return True

        result = authorize_delivery_boundary(
            u,
            owner_id,
            "report",
            report["id"],
            [reviewer_id],
            recipient_can_read=recipient_can_read,
        )
        assert result.classification == "L2"

        with pytest.raises(AppError) as error:
            authorize_delivery_boundary(
                u,
                owner_id,
                "report",
                report["id"],
                [case["ids"]["outsider"]],
                recipient_can_read=recipient_can_read,
            )
        assert error.value.info["code"] == "CLASSIFICATION_DENIED"
