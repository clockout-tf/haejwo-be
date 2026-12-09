"""확인 기록 정정과 알림 제외의 HTTP 계약을 검증한다."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic, sleep
from uuid import uuid4

import sqlalchemy as sa
from fastapi.testclient import TestClient

from app.main import create_app
from app.modules import auth
from app.modules.auth.service import csrf, issue_session
from app.modules.reminder import service as reminder
from app.platform.database.store import UnitOfWork
from tests.api_contract_checks import assert_error, assert_success
from tests.test_reminder_confirmation_policy import request_for

pytest_plugins = ("tests.test_team_absence_api",)


def _wait_for_database_lock(connection, blocking_pid):
    deadline = monotonic() + 10
    while monotonic() < deadline:
        blocked = connection.execute(
            sa.text(
                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                "WHERE :pid = ANY(pg_blocking_pids(pid)))"
            ),
            {"pid": blocking_pid},
        ).scalar_one()
        if blocked:
            return
        sleep(0.02)
    raise AssertionError("다른 트랜잭션이 잠금을 기다리지 않았습니다.")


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
    correction_key = str(uuid4())
    submitted = request(
        "author",
        "POST",
        correction_path,
        json={"reason": "확인할 수 없었습니다"},
        idempotency_key=correction_key,
    )
    correction = assert_success(
        "/confirmations/{confirmation_id}/correction-requests", "post", submitted, 202
    )
    assert correction["status"] == "pending"
    conflict = request(
        "author",
        "POST",
        correction_path,
        json={"reason": "같은 요청 키의 다른 사유"},
        idempotency_key=correction_key,
    )
    assert_error(conflict, 409, "IDEMPOTENCY_CONFLICT")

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
    exclusion_key = str(uuid4())
    changed = request(
        "admin",
        "POST",
        base + "/alert-exclusions",
        json=exclusion,
        idempotency_key=exclusion_key,
    )
    assert_success("/admin/organizations/{org_id}/alert-exclusions", "post", changed)
    conflict = request(
        "admin",
        "POST",
        base + "/alert-exclusions",
        json={**exclusion, "reason": "중복 키의 다른 내용"},
        idempotency_key=exclusion_key,
    )
    assert_error(conflict, 409, "IDEMPOTENCY_CONFLICT")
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


def test_확인하지_않은_요청이_종료되면_새_확인을_차단한다(team_absence_case):
    runtime, ids, request = team_absence_case
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        record, confirmation = request_for(unit_of_work, ids["author"])
        reminder.close_request(unit_of_work, record["kind"], record["subject_id"])

    response = request(
        "author", "POST", f"/api/v1/requests/{record['id']}/acknowledge", json={}
    )
    assert_error(response, 409, "INVALID_STATE")
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        assert unit_of_work.get("requests", record["id"])["status"] == "closed"
        assert (
            unit_of_work.get("confirmation_records", confirmation["id"])["confirmed_at"]
            is None
        )


def test_종료_이전에_확인한_요청의_재전송은_기존_확인을_유지한다(team_absence_case):
    runtime, ids, _ = team_absence_case
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        record, _ = request_for(unit_of_work, ids["author"])
        session = issue_session(unit_of_work, ids["author"])
    app = create_app(runtime.config)
    app.state.runtime = runtime
    headers = {
        "Origin": runtime.config.origin,
        "X-CSRF-Token": csrf(runtime.config.session_secret, session),
        "Idempotency-Key": str(uuid4()),
    }
    path = f"/api/v1/requests/{record['id']}/acknowledge"
    with TestClient(app) as client:
        client.cookies.set("haejwo_session", session)
        first = client.post(path, json={}, headers=headers)
        confirmed = assert_success("/requests/{request_id}/acknowledge", "post", first)
        with runtime.engine.begin() as connection:
            reminder.close_request(
                UnitOfWork(connection), record["kind"], record["subject_id"]
            )
        for key in (headers["Idempotency-Key"], str(uuid4())):
            repeated = client.post(
                path, json={}, headers={**headers, "Idempotency-Key": key}
            )
            assert (
                assert_success("/requests/{request_id}/acknowledge", "post", repeated)
                == confirmed
            )
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        assert unit_of_work.get("requests", record["id"])["status"] == "closed"
        saved = unit_of_work.get("confirmation_records", confirmed["id"])
        assert saved["confirmed_at"].isoformat() == confirmed["confirmed_at"]


def test_확인_대기_중_종료가_먼저_확정되면_확인을_차단한다(
    team_absence_case, monkeypatch
):
    runtime, ids, request = team_absence_case
    with runtime.engine.begin() as connection:
        record, confirmation = request_for(UnitOfWork(connection), ids["author"])
    attempted_lock = Event()
    original_user_by_id = auth.user_by_id

    def observe_user_lock(unit_of_work, user_id, *, lock=False):
        if user_id == ids["author"] and lock:
            attempted_lock.set()
        return original_user_by_id(unit_of_work, user_id, lock=lock)

    monkeypatch.setattr(auth, "user_by_id", observe_user_lock)
    with ThreadPoolExecutor(max_workers=1) as executor:
        with runtime.engine.begin() as connection:
            unit_of_work = UnitOfWork(connection)
            unit_of_work.lock_users(ids["author"])
            unit_of_work.get("requests", record["id"], lock=True)
            pending = executor.submit(
                request,
                "author",
                "POST",
                f"/api/v1/requests/{record['id']}/acknowledge",
                json={},
            )
            assert attempted_lock.wait(10)
            blocking_pid = connection.execute(
                sa.text("SELECT pg_backend_pid()")
            ).scalar_one()
            _wait_for_database_lock(connection, blocking_pid)
            reminder.close_request(unit_of_work, record["kind"], record["subject_id"])
        assert_error(pending.result(timeout=10), 409, "INVALID_STATE")
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        assert unit_of_work.get("requests", record["id"])["status"] == "closed"
        assert (
            unit_of_work.get("confirmation_records", confirmation["id"])["confirmed_at"]
            is None
        )


def test_확인이_먼저_확정되면_종료_후에도_확인_기록을_유지한다(
    team_absence_case, monkeypatch
):
    runtime, ids, request = team_absence_case
    with runtime.engine.begin() as connection:
        record, confirmation = request_for(UnitOfWork(connection), ids["author"])
    confirmation_saved, release_confirmation, close_started = Event(), Event(), Event()
    confirmation_pid = []
    original_change = UnitOfWork.change

    def pause_after_confirmation(unit_of_work, name, filters, **values):
        original_change(unit_of_work, name, filters, **values)
        if (
            name == "confirmation_records"
            and values.get("confirmation_kind") == "explicit"
        ):
            confirmation_pid.append(
                unit_of_work.connection.execute(
                    sa.text("SELECT pg_backend_pid()")
                ).scalar_one()
            )
            confirmation_saved.set()
            assert release_confirmation.wait(10)

    def close_request():
        with runtime.engine.begin() as connection:
            unit_of_work = UnitOfWork(connection)
            close_started.set()
            unit_of_work.lock_users(ids["author"])
            reminder.close_request(unit_of_work, record["kind"], record["subject_id"])

    monkeypatch.setattr(UnitOfWork, "change", pause_after_confirmation)
    with ThreadPoolExecutor(max_workers=2) as executor:
        pending_confirmation = executor.submit(
            request,
            "author",
            "POST",
            f"/api/v1/requests/{record['id']}/acknowledge",
            json={},
        )
        try:
            assert confirmation_saved.wait(10)
            pending_close = executor.submit(close_request)
            assert close_started.wait(10)
            with runtime.engine.connect() as connection:
                _wait_for_database_lock(connection, confirmation_pid[0])
        finally:
            release_confirmation.set()
        assert_success(
            "/requests/{request_id}/acknowledge",
            "post",
            pending_confirmation.result(timeout=10),
        )
        pending_close.result(timeout=10)
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        assert unit_of_work.get("requests", record["id"])["status"] == "closed"
        assert (
            unit_of_work.get("confirmation_records", confirmation["id"])["confirmed_at"]
            is not None
        )
