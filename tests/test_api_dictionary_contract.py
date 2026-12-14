"""팀 단어집의 HTTP 계약, 버전 충돌 및 관리자 권한을 검증한다."""

from uuid import uuid4

from tests.api_contract_checks import assert_error, assert_success

pytest_plugins = ("tests.test_team_absence_api",)


def test_팀_단어집_생성_변경과_버전_충돌_및_타인_접근을_검증한다(team_absence_case):
    _, ids, request = team_absence_case
    route = "/admin/organizations/{org_id}/dictionaries"
    path = f"/api/v1/admin/organizations/{ids['org']}/dictionaries"
    entry = {"term": "해죠", "standard_form": "해줘", "aliases": [], "enabled": True}
    body = {"scope": "organization", "expected_version_id": None, "entries": [entry]}

    assert_error(request("author", "GET", path), 404, "RESOURCE_NOT_FOUND")
    assert_error(
        request("outsider", "POST", path, json=body), 404, "RESOURCE_NOT_FOUND"
    )
    create_key = str(uuid4())
    created = assert_success(
        route,
        "post",
        request("admin", "POST", path, json=body, idempotency_key=create_key),
        201,
    )
    assert created["version_no"] == 1
    assert created["entries"] == [entry]
    conflict = request(
        "admin",
        "POST",
        path,
        json={**body, "entries": [{**entry, "term": "다른 단어"}]},
        idempotency_key=create_key,
    )
    assert_error(conflict, 409, "IDEMPOTENCY_CONFLICT")
    listing = assert_success(route, "get", request("admin", "GET", path))
    assert [item["id"] for item in listing["items"]] == [created["id"]]

    updated_body = {
        **body,
        "expected_version_id": created["version_id"],
        "entries": [{**entry, "aliases": ["해조"]}],
    }
    detail = path + f"/{created['id']}"
    update_route = route + "/{dictionary_id}"
    updated = assert_success(
        update_route, "put", request("admin", "PUT", detail, json=updated_body)
    )
    assert updated["version_no"] == 2
    assert updated["version_id"] != created["version_id"]
    assert updated["entries"] == updated_body["entries"]
    stale = request("admin", "PUT", detail, json=updated_body)
    assert_error(stale, 409, "DICTIONARY_VERSION_CONFLICT")
