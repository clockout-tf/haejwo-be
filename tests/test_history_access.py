"""업무 목록에서 연결한 보고서는 승인 이력 조회 권한을 충족해야 한다."""

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.modules.auth.service import issue_session
from app.platform.database.store import UnitOfWork
from tests.test_review_classification_visibility import (
    _add_review_output,
    _seed_company_review,
)

pytest_plugins = ["tests.test_report_edit_conflicts", "tests.test_company_workflows"]


def _check_history(get, report_id, *, visible, detail_status):
    listing = get("/workflows?limit=20")
    assert listing.status_code == 200
    items = listing.json()["data"]["items"]
    assert len(items) == 1
    assert items[0]["latest_report_id"] == (report_id if visible else None)
    assert "history_summary" not in items[0]
    projected = get("/workflows?limit=20&projection=history")
    assert projected.status_code == 200, projected.text
    item = projected.json()["data"]["items"][0]
    detail = get(f"/reports/{report_id}")
    assert detail.status_code == detail_status
    if visible:
        revision = detail.json()["data"]["current_revision"]
        assert item["history_summary"]["title"] == (
            revision["title"] if revision else ""
        )
    else:
        assert "history_summary" not in item
    approvals = get(f"/reports/{report_id}/approvals?limit=100")
    if visible:
        assert approvals.status_code == 200
        dates = [row["approved_at"] for row in approvals.json()["data"]["items"]]
        assert item["history_summary"]["latest_approved_at"] == max(dates, default=None)
    else:
        assert approvals.status_code == 404
        assert approvals.json()["error"]["code"] == "RESOURCE_NOT_FOUND"


def test_private_history_keeps_review_access_separate(review_http_case):
    runtime, seeded, *_ = review_http_case
    app = create_app(runtime.config)
    app.state.runtime = runtime
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        owner = issue_session(u, seeded["owner_id"])
        reviewer = issue_session(u, seeded["reviewer_id"])
    with TestClient(app) as client:

        def get(path):
            return client.get("/api/v1" + path)

        client.cookies.set(runtime.config.session_cookie_name, owner)
        _check_history(get, seeded["report_id"], visible=True, detail_status=200)
        client.cookies.set(runtime.config.session_cookie_name, reviewer)
        _check_history(get, seeded["report_id"], visible=False, detail_status=200)


@pytest.mark.parametrize("grant", [True, False])
def test_company_history_respects_read_grant(company_case, grant):
    request, users, runtime = company_case
    _, _, report_id, _, review_id, _ = _seed_company_review(
        company_case, read_grant=grant
    )
    _check_history(
        lambda path: request("bob", "GET", path),
        report_id,
        visible=True,
        detail_status=200,
    )
    _check_history(
        lambda path: request("charlie", "GET", path),
        report_id,
        visible=grant,
        detail_status=200 if grant else 404,
    )

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        company_id = u.get("reports", report_id)["owner_company_id"]
        _add_review_output(u, runtime, users, company_id, review_id)
    review = request("charlie", "GET", f"/review-requests/{review_id}")
    assert review.status_code == 200


def test_classification_denial_does_not_break_workflow_list(company_case):
    request, _, _ = company_case
    _, _, report_id, *_ = _seed_company_review(
        company_case, classification="L3", read_grant=False
    )
    listing = request("bob", "GET", "/workflows")
    assert listing.status_code == 200
    assert listing.json()["data"]["items"][0]["latest_report_id"] is None
    assert request("bob", "GET", f"/reports/{report_id}/approvals").status_code == 403
