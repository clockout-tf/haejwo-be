"""확인 기록 정정과 알림 제외의 HTTP 계약을 검증한다."""

from uuid import uuid4

from app.modules.reminder import service as reminder
from app.platform.database.store import UnitOfWork
from tests.api_contract_checks import assert_error, assert_success
from tests.test_reminder_confirmation_policy import request_for

pytest_plugins = ("tests.test_team_absence_api",)


def test_확인_목록과_대시보드는_본인에게_할당된_요청만_반환한다(team_absence_case):
    runtime, ids, request = team_absence_case
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        own_request, own_confirmation = request_for(unit_of_work, ids["author"])
        other_request, other_confirmation = request_for(unit_of_work, ids["recipient"])

    for role, expected, excluded in (
        ("author", own_request, other_request),
        ("recipient", other_request, own_request),
    ):
        for path, key in (
            ("/requests", "items"),
            ("/dashboard", "checklist"),
            ("/sync", "requests"),
        ):
            data = assert_success(path, "get", request(role, "GET", "/api/v1" + path))
            returned_ids = {item["id"] for item in data[key]}
            assert expected["id"] in returned_ids
            assert excluded["id"] not in returned_ids

    confirmations = assert_success(
        "/confirmations", "get", request("author", "GET", "/api/v1/confirmations")
    )
    confirmation_ids = {item["id"] for item in confirmations["items"]}
    assert own_confirmation["id"] in confirmation_ids
    assert other_confirmation["id"] not in confirmation_ids


def test_확인_정정은_본인이_요청하고_팀_관리자만_처리한다(team_absence_case):
    runtime, ids, request = team_absence_case
    with runtime.engine.begin() as connection:
        record, confirmation = request_for(UnitOfWork(connection), ids["author"])

    path = f"/api/v1/requests/{record['id']}"
    result = assert_success(
        "/requests/{request_id}", "get", request("author", "GET", path)
    )
    assert result["id"] == record["id"]
    assert_error(request("outsider", "GET", path), 404, "RESOURCE_NOT_FOUND")

    correction_path = f"/api/v1/confirmations/{confirmation['id']}/correction-requests"
    assert_error(
        request(
            "outsider",
            "POST",
            correction_path,
            json={"reason": "다른 사용자의 확인 기록"},
        ),
        404,
        "RESOURCE_NOT_FOUND",
    )
    submitted = request(
        "author", "POST", correction_path, json={"reason": "확인할 수 없었습니다"}
    )
    correction = assert_success(
        "/confirmations/{confirmation_id}/correction-requests", "post", submitted, 202
    )
    assert correction["status"] == "pending"

    base = f"/api/v1/admin/organizations/{ids['org']}"
    list_route = "/admin/organizations/{org_id}/confirmations"
    assert_error(
        request("outsider", "GET", base + "/confirmations"),
        404,
        "RESOURCE_NOT_FOUND",
    )
    listing = assert_success(
        list_route, "get", request("admin", "GET", base + "/confirmations")
    )
    assert confirmation["id"] in {item["id"] for item in listing["items"]}
    decision_path = base + f"/confirmations/{confirmation['id']}/decisions"
    decision = {"classification": "excluded", "reason": "접근 오류 확인"}
    assert_error(
        request("author", "POST", decision_path, json=decision),
        404,
        "RESOURCE_NOT_FOUND",
    )
    assert_error(
        request(
            "admin",
            "POST",
            decision_path,
            json={"classification": "confirmed", "reason": "확인 근거 없음"},
        ),
        409,
        "INVALID_STATE",
    )
    corrected = assert_success(
        list_route + "/{confirmation_id}/decisions",
        "post",
        request("admin", "POST", decision_path, json=decision),
    )
    assert corrected["classification"] == "excluded"
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        assert (
            unit_of_work.get("confirmation_corrections", correction["id"])["status"]
            == "resolved"
        )
        assert unit_of_work.get("requests", record["id"])["status"] == "open"

    exclusion = {"user_id": ids["author"], "excluded": True, "reason": "테스트"}
    denied = request("outsider", "POST", base + "/alert-exclusions", json=exclusion)
    assert_error(denied, 404, "RESOURCE_NOT_FOUND")
    changed = request("admin", "POST", base + "/alert-exclusions", json=exclusion)
    assert_success("/admin/organizations/{org_id}/alert-exclusions", "post", changed)
    with runtime.engine.begin() as connection:
        settings = UnitOfWork(connection).one("user_settings", user_id=ids["author"])
        assert settings["all_alerts_excluded"] is True


def test_일반_확인과_삭제_안내_확인은_각각_정해진_상태만_변경한다(team_absence_case):
    runtime, ids, request = team_absence_case
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        regular, _ = request_for(unit_of_work, ids["author"])
        warning = reminder.create_request(
            unit_of_work,
            ids["author"],
            None,
            "deletion_warning",
            str(uuid4()),
            warning="pdf",
        )
    regular_path = f"/api/v1/requests/{regular['id']}/acknowledge"
    assert_error(
        request(
            "author",
            "POST",
            f"/api/v1/requests/{regular['id']}/acknowledge-deletion",
            json={},
        ),
        409,
        "INVALID_STATE",
    )
    assert_error(
        request("outsider", "POST", regular_path, json={}), 404, "RESOURCE_NOT_FOUND"
    )
    confirmed = request("author", "POST", regular_path, json={})
    assert (
        assert_success("/requests/{request_id}/acknowledge", "post", confirmed)[
            "classification"
        ]
        == "confirmed"
    )
    warning_path = f"/api/v1/requests/{warning['id']}/acknowledge-deletion"
    assert_error(
        request("outsider", "POST", warning_path, json={}), 404, "RESOURCE_NOT_FOUND"
    )
    confirmed = request("author", "POST", warning_path, json={})
    assert (
        assert_success(
            "/requests/{request_id}/acknowledge-deletion", "post", confirmed
        )["status"]
        == "completed"
    )
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        assert unit_of_work.get("requests", regular["id"])["status"] == "open"
        assert (
            unit_of_work.get("requests", warning["id"])["close_reason"]
            == "deletion_acknowledged"
        )
