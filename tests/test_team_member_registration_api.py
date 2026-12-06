"""팀 관리자 가입자 조회와 팀원 등록의 HTTP 권한·경합 계약."""

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier, Event
from uuid import uuid4

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from app.core.contracts import CONTRACT
from app.main import create_app
from app.modules.auth import oauth
from app.modules.auth import service as auth_service
from app.modules.auth.service import csrf, issue_session
from app.platform.database.store import UnitOfWork
from tests.api_contract_checks import assert_error, assert_success
from tests.test_schedule_occurrences import _wait_for_database_lock

pytest_plugins = ("tests.test_team_absence_api",)


@pytest.mark.parametrize(
    ("path", "method", "extra"),
    [
        ("/admin/organizations/{org_id}/members/lookup", "post", {}),
        (
            "/admin/organizations/{org_id}/members/{user_id}",
            "put",
            {"409": {"INVALID_STATE", "IDEMPOTENCY_CONFLICT"}},
        ),
    ],
)
def test_팀관리_API는_실제_오류코드를_공식계약에_명시한다(path, method, extra):
    codes = CONTRACT["paths"][path][method]["x-error-codes"]
    expected = {
        "401": {"AUTH_REQUIRED", "SESSION_EXPIRED"},
        "403": {"CSRF_INVALID"},
        "404": {"RESOURCE_NOT_FOUND"},
        "413": {"FILE_SIZE_LIMIT"},
        "422": {"VALIDATION_ERROR"},
        "500": {"INTERNAL_ERROR"},
        **extra,
    }
    for status, required in expected.items():
        assert required <= set(codes[status])


def test_팀관리자는_정확한_이메일로_활성가입자와_소속상태를_조회한다(
    team_absence_case, caplog
):
    caplog.set_level(logging.INFO)
    runtime, ids, request = team_absence_case
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        target = unit_of_work.get("users", ids["outsider"])
        revision = unit_of_work.get("organizations", ids["org"])["revision"]
        admin_session = issue_session(unit_of_work, ids["admin"])
        admin_version = unit_of_work.get("users", ids["admin"])["state_version"]

    path = f"/api/v1/admin/organizations/{ids['org']}/members/lookup"
    route = "/admin/organizations/{org_id}/members/lookup"
    app = create_app(runtime.config)
    app.state.runtime = runtime
    with TestClient(app) as client:
        client.cookies.set("haejwo_session", admin_session)
        headers = {
            "Origin": runtime.config.origin,
            "X-CSRF-Token": csrf(runtime.config.session_secret, admin_session),
        }
        response = client.post(path, json={"email": target["email"]}, headers=headers)
        result = assert_success(route, "post", response)
        assert result == {
            "user_id": target["id"],
            "membership_state": "absent",
            "team_revision": revision,
        }
        missing = client.post(
            path, json={"email": "missing@example.test"}, headers=headers
        )
        assert assert_success(route, "post", missing)["user_id"] is None
        invalid = client.post(path, json={"email": "example.test"}, headers=headers)
        assert_error(invalid, 422, "VALIDATION_ERROR")
        member_email = "author@example.test"
        existing = client.post(path, json={"email": member_email}, headers=headers)
        assert assert_success(route, "post", existing)["membership_state"] == "member"
        inactive = client.post(
            path, json={"email": "judge@example.test"}, headers=headers
        )
        assert assert_success(route, "post", inactive)["membership_state"] == "inactive"
    assert target["email"] not in caplog.text
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        assert unit_of_work.get("users", ids["admin"])["state_version"] == admin_version
        assert unit_of_work.rows("command_keys", scope="adminLookupMember") == []
    denied = request("author", "POST", path, json={"email": target["email"]})
    assert_error(denied, 404, "RESOURCE_NOT_FOUND")
    denied = request("outsider", "POST", path, json={"email": target["email"]})
    assert_error(denied, 404, "RESOURCE_NOT_FOUND")


def test_팀관리자는_일반멤버만_등록하고_같은요청을_안전하게_재전송한다(
    team_absence_case,
):
    runtime, ids, _ = team_absence_case
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        admin_session = issue_session(unit_of_work, ids["admin"])
        revision = unit_of_work.get("organizations", ids["org"])["revision"]
        grants_before = unit_of_work.rows("resource_grants", user_id=ids["outsider"])

    path = f"/api/v1/admin/organizations/{ids['org']}/members/{ids['outsider']}"
    route = "/admin/organizations/{org_id}/members/{user_id}"
    app = create_app(runtime.config)
    app.state.runtime = runtime
    headers = {
        "Origin": runtime.config.origin,
        "X-CSRF-Token": csrf(runtime.config.session_secret, admin_session),
        "Idempotency-Key": str(uuid4()),
    }
    original_key = headers["Idempotency-Key"]
    body = {"expected_revision": revision, "expected_state": "absent"}
    with TestClient(app) as client:
        client.cookies.set("haejwo_session", admin_session)
        created = client.put(path, json=body, headers=headers)
        result = assert_success(route, "put", created)
        assert result == {
            "user_id": ids["outsider"],
            "membership_state": "member",
            "team_revision": revision + 1,
        }
        replay = client.put(path, json=body, headers=headers)
        assert assert_success(route, "put", replay) == result
        headers["Idempotency-Key"] = str(uuid4())
        stale = client.put(path, json=body, headers=headers)
        assert_error(stale, 409, "INVALID_STATE")
        wrong_state = client.put(
            path,
            json={"expected_revision": revision + 1, "expected_state": "inactive"},
            headers={**headers, "Idempotency-Key": str(uuid4())},
        )
        assert_error(wrong_state, 409, "INVALID_STATE")
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        membership = unit_of_work.one(
            "org_memberships", org_id=ids["org"], user_id=ids["outsider"]
        )
        assert membership["active"] is True
        assert membership["is_admin"] is False
        assert unit_of_work.get("organizations", ids["org"])["revision"] == revision + 1
        assert (
            unit_of_work.rows("resource_grants", user_id=ids["outsider"])
            == grants_before
        )

    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        unit_of_work.change(
            "org_memberships",
            {"org_id": ids["org"], "user_id": ids["admin"]},
            is_admin=False,
        )
    with TestClient(app) as client:
        client.cookies.set("haejwo_session", admin_session)
        headers["Idempotency-Key"] = original_key
        denied = client.put(path, json=body, headers=headers)
        assert_error(denied, 404, "RESOURCE_NOT_FOUND")


def test_중복_이메일은_어느_계정의_식별자도_반환하지않는다(team_absence_case):
    runtime, ids, request = team_absence_case
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        target = unit_of_work.get("users", ids["outsider"])
        duplicate = unit_of_work.add(
            "users",
            google_sub=f"duplicate-{uuid4()}",
            email=target["email"].upper(),
            display_name="다른 가입자",
            status="active",
            state_version=0,
        )
    path = f"/api/v1/admin/organizations/{ids['org']}/members/lookup"
    response = request("admin", "POST", path, json={"email": target["email"]})
    assert_error(response, 422, "VALIDATION_ERROR")
    assert target["id"] not in response.text
    assert duplicate["id"] not in response.text


def test_조회후_같은이메일의_활성계정이_생기면_팀원등록을_차단한다(
    team_absence_case,
):
    runtime, ids, request = team_absence_case
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        target = unit_of_work.get("users", ids["outsider"])
        revision = unit_of_work.get("organizations", ids["org"])["revision"]
    base = f"/api/v1/admin/organizations/{ids['org']}/members"
    lookup = request("admin", "POST", base + "/lookup", json={"email": target["email"]})
    assert lookup.status_code == 200
    assert lookup.json()["data"]["user_id"] == target["id"]

    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        duplicate = unit_of_work.add(
            "users",
            google_sub=f"duplicate-{uuid4()}",
            email=target["email"].upper(),
            display_name="다른 가입자",
            status="active",
            state_version=0,
        )
    body = {"expected_revision": revision, "expected_state": "absent"}
    response = request("admin", "PUT", f"{base}/{target['id']}", json=body)
    assert_error(response, 422, "VALIDATION_ERROR")
    assert target["id"] not in response.text
    assert duplicate["id"] not in response.text
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        assert (
            unit_of_work.one("org_memberships", org_id=ids["org"], user_id=target["id"])
            is None
        )
        assert unit_of_work.get("organizations", ids["org"])["revision"] == revision
        unit_of_work.change("users", {"id": duplicate["id"]}, status="withdrawing")

    registered = request("admin", "PUT", f"{base}/{target['id']}", json=body)
    assert registered.status_code == 200
    assert registered.json()["data"]["user_id"] == target["id"]


def test_팀원등록과_같은이메일의_신규가입은_서로_확정순서를_지킨다(
    team_absence_case, monkeypatch
):
    runtime, ids, request = team_absence_case
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        target = unit_of_work.get("users", ids["outsider"])
        revision = unit_of_work.get("organizations", ids["org"])["revision"]
    ready, release = Event(), Event()
    backend_pid = []
    lookup = auth_service.service_lookup_email

    def pause_after_lookup(unit_of_work, email):
        matches = lookup(unit_of_work, email)
        backend_pid.append(
            unit_of_work.connection.execute(
                sa.text("SELECT pg_backend_pid()")
            ).scalar_one()
        )
        ready.set()
        assert release.wait(15)
        return matches

    class Provider:
        @staticmethod
        def protect_credentials(values):
            return {"fixture": True}

    monkeypatch.setattr(auth_service, "service_lookup_email", pause_after_lookup)
    monkeypatch.setattr(runtime.adapters, "google", Provider())
    monkeypatch.setattr(
        oauth,
        "exchange_callback",
        lambda *_: (
            {"started_at": datetime.now(timezone.utc).isoformat(), "target": "/"},
            {
                "sub": str(uuid4()),
                "email": target["email"].upper(),
                "name": "신규 가입자",
            },
            {"access_token": "fixture-token"},
        ),
    )
    path = f"/api/v1/admin/organizations/{ids['org']}/members/{target['id']}"
    body = {"expected_revision": revision, "expected_state": "absent"}
    with ThreadPoolExecutor(max_workers=2) as workers:
        registration = workers.submit(request, "admin", "PUT", path, json=body)
        try:
            assert ready.wait(5)
            signup = workers.submit(
                oauth.callback,
                runtime,
                {},
                None,
                lambda *_: None,
                "fixture-browser",
                mark_reauthorized=lambda *_: None,
            )
            _wait_for_database_lock(runtime.engine, backend_pid[0])
        finally:
            release.set()
        assert registration.result(timeout=10).status_code == 200
        assert signup.result(timeout=10).status_code == 303
    with runtime.engine.begin() as connection:
        users = lookup(UnitOfWork(connection), target["email"])
        assert len(users) == 2


def test_관리자_권한을_변경하지않고_기존_멤버등록은_변경없이_완료한다(
    team_absence_case,
):
    runtime, ids, request = team_absence_case
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        revision = unit_of_work.get("organizations", ids["org"])["revision"]
        unit_of_work.add(
            "org_memberships",
            org_id=ids["org"],
            user_id=ids["outsider"],
            active=True,
            is_admin=True,
        )
    base = f"/api/v1/admin/organizations/{ids['org']}/members"
    result = request(
        "admin",
        "PUT",
        f"{base}/{ids['author']}",
        json={"expected_revision": revision, "expected_state": "member"},
    )
    data = assert_success(
        "/admin/organizations/{org_id}/members/{user_id}", "put", result
    )
    assert data["membership_state"] == "member"
    assert data["team_revision"] == revision
    denied = request(
        "admin",
        "PUT",
        f"{base}/{ids['admin']}",
        json={"expected_revision": revision, "expected_state": "member"},
    )
    assert_error(denied, 409, "INVALID_STATE")
    denied_other_admin = request(
        "admin",
        "PUT",
        f"{base}/{ids['outsider']}",
        json={"expected_revision": revision, "expected_state": "member"},
    )
    assert_error(denied_other_admin, 409, "INVALID_STATE")
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        assert unit_of_work.get("organizations", ids["org"])["revision"] == revision
        assert (
            unit_of_work.one(
                "org_memberships", org_id=ids["org"], user_id=ids["admin"]
            )["is_admin"]
            is True
        )
        assert (
            unit_of_work.one(
                "org_memberships", org_id=ids["org"], user_id=ids["outsider"]
            )["is_admin"]
            is True
        )


def test_비활성_팀원을_일반멤버로_다시등록하고_비인가요청은_차단한다(
    team_absence_case,
):
    runtime, ids, request = team_absence_case
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        revision = unit_of_work.get("organizations", ids["org"])["revision"]
        session = issue_session(unit_of_work, ids["admin"])
    path = f"/api/v1/admin/organizations/{ids['org']}/members/{ids['judge']}"
    route = "/admin/organizations/{org_id}/members/{user_id}"
    body = {"expected_revision": revision, "expected_state": "inactive"}
    assert_error(request("author", "PUT", path, json=body), 404, "RESOURCE_NOT_FOUND")
    assert_error(request("outsider", "PUT", path, json=body), 404, "RESOURCE_NOT_FOUND")

    app = create_app(runtime.config)
    app.state.runtime = runtime
    with TestClient(app) as client:
        assert_error(client.put(path, json=body), 401, "AUTH_REQUIRED")
        client.cookies.set("haejwo_session", session)
        denied = client.put(
            path,
            json=body,
            headers={"Origin": runtime.config.origin, "Idempotency-Key": str(uuid4())},
        )
        assert_error(denied, 403, "CSRF_INVALID")
    result = request("admin", "PUT", path, json=body)
    data = assert_success(route, "put", result)
    assert data["membership_state"] == "member"
    assert data["team_revision"] == revision + 1
    with runtime.engine.begin() as connection:
        membership = UnitOfWork(connection).one(
            "org_memberships", org_id=ids["org"], user_id=ids["judge"]
        )
        assert membership["active"] is True
        assert membership["is_admin"] is False


def test_팀관리_요청은_최대본문크기를_초과하면_차단한다(team_absence_case):
    runtime, ids, _ = team_absence_case
    with runtime.engine.begin() as connection:
        session = issue_session(UnitOfWork(connection), ids["admin"])
    app = create_app(runtime.config)
    app.state.runtime = runtime
    headers = {
        "Origin": runtime.config.origin,
        "X-CSRF-Token": csrf(runtime.config.session_secret, session),
        "Idempotency-Key": str(uuid4()),
        "Content-Type": "application/json",
    }
    base = f"/api/v1/admin/organizations/{ids['org']}/members"
    with TestClient(app) as client:
        client.cookies.set("haejwo_session", session)
        for method, path, contract_path in (
            ("POST", base + "/lookup", "/admin/organizations/{org_id}/members/lookup"),
            (
                "PUT",
                base + f"/{ids['outsider']}",
                "/admin/organizations/{org_id}/members/{user_id}",
            ),
        ):
            response = client.request(
                method, path, content=b" " * 2_000_001, headers=headers
            )
            assert_error(response, 413, "FILE_SIZE_LIMIT")
            assert (
                "413" in CONTRACT["paths"][contract_path][method.lower()]["responses"]
            )


def test_동일_revision으로_동시등록하면_하나만_확정된다(team_absence_case):
    runtime, ids, _ = team_absence_case
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        session = issue_session(unit_of_work, ids["admin"])
        revision = unit_of_work.get("organizations", ids["org"])["revision"]
        users = []
        for _ in range(2):
            identifier = str(uuid4())
            users.append(
                unit_of_work.add(
                    "users",
                    id=identifier,
                    google_sub=f"team-race-{identifier}",
                    email=f"{identifier}@example.test",
                    display_name="가입자",
                    status="active",
                    state_version=0,
                )["id"]
            )
    app = create_app(runtime.config)
    app.state.runtime = runtime
    barrier = Barrier(2)

    def add(user_id):
        with TestClient(app) as client:
            client.cookies.set("haejwo_session", session)
            barrier.wait(timeout=10)
            return client.put(
                f"/api/v1/admin/organizations/{ids['org']}/members/{user_id}",
                json={"expected_revision": revision, "expected_state": "absent"},
                headers={
                    "Origin": runtime.config.origin,
                    "X-CSRF-Token": csrf(runtime.config.session_secret, session),
                    "Idempotency-Key": str(uuid4()),
                },
            )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(add, users))
    assert sorted(response.status_code for response in results) == [200, 409]
    assert_error(
        next(response for response in results if response.status_code == 409),
        409,
        "INVALID_STATE",
    )
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        assert unit_of_work.get("organizations", ids["org"])["revision"] == revision + 1
        assert (
            sum(
                unit_of_work.one("org_memberships", org_id=ids["org"], user_id=user)
                is not None
                for user in users
            )
            == 1
        )


@pytest.mark.parametrize("blocked_user", ["admin", "outsider"])
def test_등록대기중_관리자권한회수나_대상탈퇴를_확정전에_재검사한다(
    team_absence_case, blocked_user
):
    runtime, ids, _ = team_absence_case
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        session = issue_session(unit_of_work, ids["admin"])
        revision = unit_of_work.get("organizations", ids["org"])["revision"]
    app = create_app(runtime.config)
    app.state.runtime = runtime

    def add_member():
        with TestClient(app) as client:
            client.cookies.set("haejwo_session", session)
            return client.put(
                f"/api/v1/admin/organizations/{ids['org']}/members/{ids['outsider']}",
                json={"expected_revision": revision, "expected_state": "absent"},
                headers={
                    "Origin": runtime.config.origin,
                    "X-CSRF-Token": csrf(runtime.config.session_secret, session),
                    "Idempotency-Key": str(uuid4()),
                },
            )

    with ThreadPoolExecutor(max_workers=1) as pool:
        with runtime.engine.begin() as connection:
            unit_of_work = UnitOfWork(connection)
            unit_of_work.lock_users(ids[blocked_user])
            blocker = connection.exec_driver_sql("SELECT pg_backend_pid()").scalar_one()
            pending = pool.submit(add_member)
            _wait_for_database_lock(runtime.engine, blocker)
            if blocked_user == "admin":
                unit_of_work.change(
                    "org_memberships",
                    {"org_id": ids["org"], "user_id": ids["admin"]},
                    is_admin=False,
                )
            else:
                unit_of_work.change(
                    "users", {"id": ids["outsider"]}, status="withdrawing"
                )
        response = pending.result(timeout=10)
    assert_error(response, 404, "RESOURCE_NOT_FOUND")
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        assert unit_of_work.get("organizations", ids["org"])["revision"] == revision
        assert (
            unit_of_work.one(
                "org_memberships", org_id=ids["org"], user_id=ids["outsider"]
            )
            is None
        )
