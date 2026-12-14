"""회사 검토 이력의 접근권과 작성자 계정 생명주기를 분리해 검증한다."""

from copy import deepcopy

import pytest

from app.modules.auth import begin_withdrawal
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import read_ref
from tests.test_poc_company import _create, company_case
from tests.test_poc_company_delivery import _approve, _company_form, _connect
from tests.test_poc_company_registration import _change_member, _data

__all__ = ["company_case"]


def _approved_review(company_case, *, reviewer_admin):
    request, users, runtime = company_case
    company = _data(
        request(
            "operator",
            "POST",
            "/ops/companies",
            json={
                "initial_admin_id": users["alice"],
                "name": "회사 검토 보존",
                "quota_bytes": 10_000_000,
            },
        ),
        201,
    )
    _change_member(
        request, users, company["id"], "bob", revision=1, admin=reviewer_admin
    )
    _change_member(request, users, company["id"], "charlie", revision=2)
    template, definition = _company_form(request, runtime, company["id"])
    _connect(runtime, users["alice"])
    approval, _ = _approve(
        company_case, company["id"], template, definition, ["history@example.test"]
    )
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        stored = deepcopy(u.get("approvals", approval["id"]))
        review = u.one("review_requests", revision_id=approval["revision_id"])
        frozen = {
            item["file_ref_id"]: read_ref(
                u, runtime.storage, u.get("file_refs", item["file_ref_id"])
            )
            for item in u.rows("approval_files", approval_id=approval["id"])
        }
    assert frozen
    return company["id"], review, stored, frozen


@pytest.mark.parametrize("reviewer_admin", [True, False])
def test_작성자_탈퇴와_관리자_공석에도_기존_검토와_승인본을_읽고_변경은_거절한다(
    company_case, reviewer_admin
):
    request, users, runtime = company_case
    company_id, review, approval, frozen = _approved_review(
        company_case, reviewer_admin=reviewer_admin
    )
    path = f"/review-requests/{review['id']}"
    _data(request("bob", "GET", path), 200)
    with runtime.engine.begin() as connection:
        begin_withdrawal(UnitOfWork(connection), users["alice"])

    detail = _data(request("bob", "GET", path), 200)
    assert detail["review"]["id"] == review["id"]
    assert detail["review"]["status"] == "approved"
    assert detail["can_approve"] is False and detail["can_reject"] is False
    listed = _data(
        request("bob", "GET", "/review-requests", params={"status": "approved"}),
        200,
    )
    assert review["id"] in {item["id"] for item in listed["items"]}
    denied = request(
        "bob",
        "POST",
        path + "/approve",
        json={
            "expected_revision_id": review["revision_id"],
            "expected_config_digest": review["config_digest"],
        },
    )
    assert denied.status_code == 404, denied.text
    assert denied.json()["error"]["code"] == "RESOURCE_NOT_FOUND"
    assert request("charlie", "GET", path).status_code == 404
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("companies", company_id)["status"] == (
            "active" if reviewer_admin else "admin_vacant"
        )
        assert u.get("approvals", approval["id"]) == approval
        for ref_id, expected in frozen.items():
            assert read_ref(u, runtime.storage, u.get("file_refs", ref_id)) == expected


def test_검토자가_아닌_회사_보고서_읽기_권한도_이력을_읽고_회수하면_즉시_차단한다(
    company_case,
):
    request, users, runtime = company_case
    company_id, review, _, _ = _approved_review(company_case, reviewer_admin=True)
    path = f"/review-requests/{review['id']}"
    assert request("charlie", "GET", path).status_code == 404
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        report_id = u.get("report_revisions", review["revision_id"])["report_id"]
    grant = {
        "resource_kind": "report",
        "resource_id": report_id,
        "user_id": users["charlie"],
        "role": "reader",
    }
    for active in (True, False):
        with runtime.engine.begin() as connection:
            revision = UnitOfWork(connection).get("companies", company_id)["revision"]
        _data(
            request(
                "bob",
                "PUT",
                f"/admin/companies/{company_id}/grants",
                json={
                    **grant,
                    "active": active,
                    "expected_company_revision": revision,
                },
            ),
            200,
        )
        if active:
            detail = _data(request("charlie", "GET", path), 200)
            assert detail["can_approve"] is False
            assert detail["can_reject"] is False
        else:
            assert request("charlie", "GET", path).status_code == 404


@pytest.mark.parametrize("mismatch", ["revision_and_run_owner", "run_owner"])
def test_회사_검토의_보고서_버전_실행_소유권이_불일치하면_읽기를_거절한다(
    company_case, mismatch
):
    request, users, runtime = company_case
    _, review, _, _ = _approved_review(company_case, reviewer_admin=True)
    foreign = _create(request, users["charlie"], "다른 회사")
    scope = {"kind": "company", "company_id": foreign["id"], "org_id": None}
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        revision = u.get("report_revisions", review["revision_id"])
        # DB에 소유자 간 복합 FK가 없는 과거의 불일치 행도 fail closed 한다.
        u.change(
            "workflow_runs",
            {"id": revision["run_id"]},
            owner_company_id=foreign["id"],
            work_context=scope,
        )
        if mismatch == "revision_and_run_owner":
            u.change(
                "report_revisions",
                {"id": revision["id"]},
                owner_company_id=foreign["id"],
                work_context=scope,
            )
    denied = request("bob", "GET", f"/review-requests/{review['id']}")
    assert denied.status_code == 404, denied.text
    assert denied.json()["error"]["code"] == "RESOURCE_NOT_FOUND"
