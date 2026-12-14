"""설정과 부재 API의 성공·오류 응답을 공식 계약과 대조한다."""

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.modules.auth.service import csrf, issue_session
from app.platform.database.store import UnitOfWork
from tests.api_contract_checks import assert_error, assert_success

pytest_plugins = ("tests.test_security_boundaries",)


@pytest.fixture
def settings_client(clients):
    app, runtime, ids = clients
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        sessions = {
            role: issue_session(u, ids[role]) for role in ("author", "outsider")
        }
    with TestClient(app) as client:
        yield client, runtime, ids, sessions


def _headers(runtime, session, *, key=None):
    return {
        "Origin": runtime.config.origin,
        "X-CSRF-Token": csrf(runtime.config.session_secret, session),
        "Idempotency-Key": key or str(uuid4()),
    }


def test_설정과_가이드는_변경되며_이전_설정_버전은_거절된다(settings_client):
    client, runtime, _, sessions = settings_client
    session = sessions["author"]
    client.cookies.set("haejwo_session", session)
    current = client.get("/api/v1/settings").json()["data"]
    request = {
        "expected_settings_version": current["settings_version"],
        "sound_enabled": False,
    }

    changed = client.patch(
        "/api/v1/settings", json=request, headers=_headers(runtime, session)
    )
    data = assert_success("/settings", "patch", changed, 200)
    assert data["sound_enabled"] is False
    assert data["settings_version"] == current["settings_version"] + 1

    stale = client.patch(
        "/api/v1/settings", json=request, headers=_headers(runtime, session)
    )
    assert_error(stale, 409, "SETTINGS_VERSION_CONFLICT")

    progress = {"step": 3, "completed": False, "skipped": False}
    guide_headers = _headers(runtime, session)
    saved = client.put(
        "/api/v1/settings/guide-progress",
        json=progress,
        headers=guide_headers,
    )
    assert assert_success("/settings/guide-progress", "put", saved, 200) == progress
    assert client.get("/api/v1/settings").json()["data"]["guide_progress"] == progress
    replay = client.put(
        "/api/v1/settings/guide-progress", json=progress, headers=guide_headers
    )
    assert assert_success("/settings/guide-progress", "put", replay) == progress
    conflict = client.put(
        "/api/v1/settings/guide-progress",
        json={**progress, "step": 4},
        headers=guide_headers,
    )
    assert_error(conflict, 409, "IDEMPOTENCY_CONFLICT")
    client.cookies.set("haejwo_session", sessions["outsider"])
    other_settings = assert_success("/settings", "get", client.get("/api/v1/settings"))
    assert other_settings["guide_progress"] != progress


def test_부재_등록_재전송_수정_삭제와_타인_접근을_검증한다(settings_client):
    client, runtime, _, sessions = settings_client
    owner = sessions["author"]
    client.cookies.set("haejwo_session", owner)
    start = datetime.now(timezone.utc) + timedelta(days=7)
    absence = {
        "start_at": start.isoformat(),
        "end_at": (start + timedelta(hours=2)).isoformat(),
        "timezone": "UTC",
        "absence_type": "half_day",
    }
    headers = _headers(runtime, owner)
    created = client.post("/api/v1/settings/absences", json=absence, headers=headers)
    row = assert_success("/settings/absences", "post", created, 201)
    replay = client.post("/api/v1/settings/absences", json=absence, headers=headers)
    assert assert_success("/settings/absences", "post", replay, 201)["id"] == row["id"]
    changed_replay = client.post(
        "/api/v1/settings/absences",
        json={**absence, "absence_type": "annual_leave"},
        headers=headers,
    )
    assert_error(changed_replay, 409, "IDEMPOTENCY_CONFLICT")
    path = f"/api/v1/settings/absences/{row['id']}"
    invalid = {**absence, "end_at": start.isoformat()}
    response = client.patch(path, json=invalid, headers=_headers(runtime, owner))
    assert_error(response, 422, "VALIDATION_ERROR")

    outsider = sessions["outsider"]
    client.cookies.set("haejwo_session", outsider)
    other_absences = assert_success(
        "/settings/absences", "get", client.get("/api/v1/settings/absences")
    )
    assert row["id"] not in {item["id"] for item in other_absences["items"]}
    denied = client.patch(path, json=absence, headers=_headers(runtime, outsider))
    assert_error(denied, 404, "RESOURCE_NOT_FOUND")
    denied = client.delete(path, headers=_headers(runtime, outsider))
    assert_error(denied, 404, "RESOURCE_NOT_FOUND")

    client.cookies.set("haejwo_session", owner)
    own_absences = assert_success(
        "/settings/absences", "get", client.get("/api/v1/settings/absences")
    )
    assert row["id"] in {item["id"] for item in own_absences["items"]}
    updated = {**absence, "absence_type": "vacation"}
    update_key = str(uuid4())
    update_headers = _headers(runtime, owner, key=update_key)
    response = client.patch(path, json=updated, headers=update_headers)
    saved = assert_success("/settings/absences/{absence_id}", "patch", response, 200)
    assert saved["id"] == row["id"]
    assert saved["absence_type"] == "vacation"
    update_conflict = client.patch(
        path,
        json={**updated, "absence_type": "annual_leave"},
        headers=update_headers,
    )
    assert_error(update_conflict, 409, "IDEMPOTENCY_CONFLICT")
    delete_headers = _headers(runtime, owner)
    response = client.delete(path, headers=delete_headers)
    assert_success("/settings/absences/{absence_id}", "delete", response, 200)
    delete_conflict = client.delete(
        path,
        params={"conflict_probe": "different-request"},
        headers=delete_headers,
    )
    assert_error(delete_conflict, 409, "IDEMPOTENCY_CONFLICT")
    assert client.get("/api/v1/settings/absences").json()["data"]["items"] == []


def test_공용_양식_상세와_없는_양식_오류가_계약과_일치한다(settings_client):
    client, _, ids, sessions = settings_client
    client.cookies.set("haejwo_session", sessions["author"])
    response = client.get(f"/api/v1/templates/{ids['template']}")
    template = assert_success("/templates/{template_id}", "get", response, 200)
    assert template["id"] == ids["template"]
    missing = client.get(f"/api/v1/templates/{uuid4()}")
    assert_error(missing, 404, "RESOURCE_NOT_FOUND")


def test_본인_기기를_등록하고_PC_명령을_조회하며_타인_접근을_차단한다(settings_client):
    client, runtime, _, sessions = settings_client
    owner = sessions["author"]
    device_id = str(uuid4())
    client.cookies.set("haejwo_session", owner)
    registered = client.post(
        "/api/v1/devices/heartbeat",
        json={"device_id": device_id},
        headers=_headers(runtime, owner),
    )
    assert assert_success("/devices/heartbeat", "post", registered)["id"] == device_id
    path = f"/api/v1/devices/{device_id}/commands"
    commands = assert_success("/devices/{device_id}/commands", "get", client.get(path))
    assert commands["items"] == []

    outsider = sessions["outsider"]
    client.cookies.set("haejwo_session", outsider)
    assert_error(client.get(path), 404, "RESOURCE_NOT_FOUND")
    denied = client.post(
        "/api/v1/devices/heartbeat",
        json={"device_id": device_id},
        headers=_headers(runtime, outsider),
    )
    assert_error(denied, 404, "RESOURCE_NOT_FOUND")
