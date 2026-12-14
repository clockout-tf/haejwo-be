"""팀 관리자의 구성원 및 부재 조회에 대한 PostgreSQL HTTP 회귀."""

from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from redis import Redis

from app.bootstrap import Runtime
from app.core.config import Config
from app.main import create_app
from app.modules.auth.service import csrf, issue_session
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from scripts.seed import seed
from tests.api_contract_checks import assert_error


@pytest.fixture
def team_absence_case(
    postgres_database_url,
    isolated_redis_url,
    tmp_path,
    validate_pdf_test_fonts,
):
    regular, bold = validate_pdf_test_fonts
    config = Config(
        _env_file=None,
        app_env="test",
        use_test_adapters=True,
        cookie_secure=False,
        database_url=postgres_database_url,
        redis_url=isolated_redis_url,
        document_index_backend="memory",
        storage_dir=tmp_path,
        session_secret="team-absence-test-secret",
        origin="http://testserver",
        pdf_font_regular=regular,
        pdf_font_bold=bold,
    )
    runtime = Runtime(config)
    metadata.create_all(runtime.engine)
    ids = seed(runtime.engine)
    redis = Redis.from_url(isolated_redis_url)
    redis.delete(
        *(f"member-lookup:admission:{{{user_id}}}" for user_id in ids.values())
    )
    redis.close()
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        other_team = u.add("organizations", name="다른 팀")
        u.add(
            "org_memberships",
            org_id=other_team["id"],
            user_id=ids["outsider"],
            is_admin=True,
            active=True,
        )
        u.change("users", {"id": ids["reviewer"]}, status="withdrawing")
        u.change(
            "org_memberships",
            {"org_id": ids["org"], "user_id": ids["judge"]},
            active=False,
        )
        u.change(
            "user_settings", {"user_id": ids["recipient"]}, all_alerts_excluded=True
        )
        absence = u.add(
            "absence_periods",
            user_id=ids["recipient"],
            changed_by=ids["recipient"],
            start_at=u.timestamp,
            end_at=u.timestamp + timedelta(hours=4),
            timezone="Asia/Seoul",
            absence_type="half_day",
        )
        sessions = {
            role: issue_session(u, ids[role])
            for role in ("admin", "author", "outsider", "recipient")
        }
        ids["other_team"] = other_team["id"]
        ids["absence"] = absence["id"]

    app = create_app(config)
    app.state.runtime = runtime
    try:
        with TestClient(app, raise_server_exceptions=False) as client:

            def request(
                role: str, method: str, path: str, *, idempotency_key=None, **kwargs
            ):
                token = sessions.get(role)
                client.cookies.clear()
                if token:
                    client.cookies.set("haejwo_session", token)
                headers = {"Origin": config.origin}
                if method != "GET":
                    headers.update(
                        {
                            "X-CSRF-Token": csrf(config.session_secret, token),
                            "Idempotency-Key": idempotency_key or str(uuid4()),
                        }
                    )
                return client.request(method, path, headers=headers, **kwargs)

            yield runtime, ids, request
    finally:
        runtime.telemetry.shutdown()
        runtime.engine.dispose()


def test_팀_관리자는_활성_팀원과_알림_제외_상태를_조회한다(team_absence_case):
    _, ids, request = team_absence_case
    path = f"/api/v1/admin/organizations/{ids['org']}/members"

    response = request("admin", "GET", path)

    assert response.status_code == 200, response.json()
    members = response.json()["data"]["items"]
    members_by_id = {member["user_id"]: member for member in members}
    assert set(members_by_id) == {
        ids["admin"],
        ids["author"],
        ids["flow"],
        ids["recipient"],
        ids["assignee"],
    }
    assert members_by_id[ids["flow"]]["display_name"] == "Flow 실습 작성자"
    assert members_by_id[ids["recipient"]]["display_name"] == "수신자"
    assert members_by_id[ids["recipient"]]["all_alerts_excluded"] is True
    assert all(
        set(member) == {"user_id", "display_name", "all_alerts_excluded"}
        for member in members
    )

    first = request("admin", "GET", path, params={"limit": 1})
    assert first.status_code == 200
    first_page = first.json()["data"]
    assert len(first_page["items"]) == 1
    second = request(
        "admin", "GET", path, params={"limit": 1, "cursor": first_page["next_cursor"]}
    )
    assert second.status_code == 200
    assert (
        first_page["items"][0]["user_id"]
        != second.json()["data"]["items"][0]["user_id"]
    )


def test_팀_관리자는_팀원의_부재를_조회하고_정정한다(team_absence_case):
    _, ids, request = team_absence_case
    base = f"/api/v1/admin/organizations/{ids['org']}/users/{ids['recipient']}/absences"

    response = request("admin", "GET", base)
    assert response.status_code == 200, response.json()
    [absence] = response.json()["data"]["items"]
    assert absence["id"] == ids["absence"]
    assert absence["absence_type"] == "half_day"
    assert set(absence) == {"id", "start_at", "end_at", "timezone", "absence_type"}

    updated_absence = {
        "start_at": absence["start_at"],
        "end_at": absence["end_at"],
        "timezone": "Asia/Seoul",
        "absence_type": "annual_leave",
    }
    for role in ("author", "outsider"):
        denied = request(
            role, "PATCH", f"{base}/{ids['absence']}", json=updated_absence
        )
        assert denied.status_code == 404
        assert denied.json()["error"]["code"] == "RESOURCE_NOT_FOUND"
    correction_key = str(uuid4())
    updated = request(
        "admin",
        "PATCH",
        f"{base}/{ids['absence']}",
        json=updated_absence,
        idempotency_key=correction_key,
    )
    assert updated.status_code == 200, updated.json()
    assert updated.json()["data"]["absence_type"] == "annual_leave"
    conflict = request(
        "admin",
        "PATCH",
        f"{base}/{ids['absence']}",
        json={**updated_absence, "absence_type": "vacation"},
        idempotency_key=correction_key,
    )
    assert_error(conflict, 409, "IDEMPOTENCY_CONFLICT")
    after = request("admin", "GET", base)
    assert after.json()["data"]["items"][0]["absence_type"] == "annual_leave"


def test_팀_관리자_권한과_구성원_소속이_없으면_조회하지_못한다(team_absence_case):
    runtime, ids, request = team_absence_case
    members = f"/api/v1/admin/organizations/{ids['org']}/members"
    absence = (
        f"/api/v1/admin/organizations/{ids['org']}/users/{ids['recipient']}/absences"
    )
    assert_error(request("anonymous", "GET", members), 401, "AUTH_REQUIRED")
    assert_error(request("anonymous", "GET", absence), 401, "AUTH_REQUIRED")
    for role in ("author", "outsider"):
        assert_error(request(role, "GET", members), 404, "RESOURCE_NOT_FOUND")
        assert_error(request(role, "GET", absence), 404, "RESOURCE_NOT_FOUND")

    other_team_target = f"/api/v1/admin/organizations/{ids['other_team']}/users/{ids['recipient']}/absences"
    assert_error(
        request("outsider", "GET", other_team_target), 404, "RESOURCE_NOT_FOUND"
    )
    withdrawing = (
        f"/api/v1/admin/organizations/{ids['org']}/users/{ids['reviewer']}/absences"
    )
    assert_error(request("admin", "GET", withdrawing), 404, "RESOURCE_NOT_FOUND")

    with runtime.engine.begin() as connection:
        UnitOfWork(connection).change(
            "org_memberships",
            {"org_id": ids["org"], "user_id": ids["recipient"]},
            active=False,
        )
    assert_error(request("admin", "GET", absence), 404, "RESOURCE_NOT_FOUND")

    with runtime.engine.begin() as connection:
        UnitOfWork(connection).change(
            "org_memberships",
            {"org_id": ids["org"], "user_id": ids["admin"]},
            is_admin=False,
        )
    assert_error(request("admin", "GET", members), 404, "RESOURCE_NOT_FOUND")
