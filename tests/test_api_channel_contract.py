"""테스트 대역을 사용한 알림 채널 연결·해제 계약을 검증한다."""

from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from fastapi.testclient import TestClient

from app.core.contracts import CONTRACT
from app.modules.auth.service import csrf, issue_session
from app.platform.database.store import UnitOfWork
from tests.api_contract_checks import assert_error, assert_success

pytest_plugins = ("tests.test_security_boundaries", "tests.test_event_stream")


def test_알림_연동과_목적지를_연결하고_각각_해제한다(clients):
    app, runtime, ids = clients
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        sessions = {
            role: issue_session(unit_of_work, ids[role])
            for role in ("author", "outsider")
        }

    def headers(session, *, key=None):
        return {
            "Origin": runtime.config.origin,
            "X-CSRF-Token": csrf(runtime.config.session_secret, session),
            "Idempotency-Key": key or str(uuid4()),
        }

    with TestClient(app) as client:
        owner = sessions["author"]
        client.cookies.set("haejwo_session", owner)
        invalid = client.post(
            "/api/v1/integrations/channel/start",
            json={"provider": "discord", "credential": "invalid-token"},
            headers=headers(owner),
        )
        assert_error(invalid, 422, "SOURCE_ACCESS_FAILED")
        assert (
            "SOURCE_ACCESS_FAILED"
            in CONTRACT["paths"]["/integrations/channel/start"]["post"][
                "x-error-codes"
            ]["422"]
        )
        response = client.post(
            "/api/v1/integrations/channel/start",
            json={"provider": "discord", "credential": "test-token"},
            headers=headers(owner),
        )
        connection = assert_success("/integrations/channel/start", "post", response)
        assert connection["status"] == "connected"
        integration_id = connection["integration_id"]
        channel_body = {
            "provider": "discord",
            "integration_id": integration_id,
            "target_ref": "private",
        }
        outsider = sessions["outsider"]
        client.cookies.set("haejwo_session", outsider)
        assert_error(
            client.post(
                "/api/v1/channels", json=channel_body, headers=headers(outsider)
            ),
            404,
            "RESOURCE_NOT_FOUND",
        )
        client.cookies.set("haejwo_session", owner)
        response = client.post(
            "/api/v1/channels",
            json=channel_body,
            headers=headers(owner),
        )
        channel = assert_success("/channels", "post", response, 201)
        assert channel["status"] == "active"
        channel_path = f"/api/v1/channels/{channel['id']}"
        owner_channels = assert_success(
            "/channels", "get", client.get("/api/v1/channels")
        )
        assert channel["id"] in {item["id"] for item in owner_channels["items"]}
        client.cookies.set("haejwo_session", outsider)
        outsider_channels = assert_success(
            "/channels", "get", client.get("/api/v1/channels")
        )
        assert channel["id"] not in {item["id"] for item in outsider_channels["items"]}
        assert_error(
            client.delete(channel_path, headers=headers(outsider)),
            404,
            "RESOURCE_NOT_FOUND",
        )
        integration_path = f"/api/v1/integrations/{integration_id}/disconnect"
        assert_error(
            client.post(
                integration_path,
                json={"delete_collected_data": False},
                headers=headers(outsider),
            ),
            404,
            "RESOURCE_NOT_FOUND",
        )

        client.cookies.set("haejwo_session", owner)
        disconnect_key = str(uuid4())
        deleted = client.delete(
            channel_path, headers=headers(owner, key=disconnect_key)
        )
        assert_success(
            "/channels/{channel_id}",
            "delete",
            deleted,
        )
        disconnect_conflict = client.delete(
            channel_path,
            params={"conflict_probe": "different-request"},
            headers=headers(owner, key=disconnect_key),
        )
        assert_error(disconnect_conflict, 409, "IDEMPOTENCY_CONFLICT")
        assert_error(
            client.post(
                integration_path,
                json={"delete_collected_data": True},
                headers=headers(owner),
            ),
            409,
            "INVALID_STATE",
        )
        response = client.post(
            integration_path,
            json={"delete_collected_data": False},
            headers=headers(owner),
        )
        deletion = assert_success(
            "/integrations/{integration_id}/disconnect", "post", response, 202
        )
        assert_error(
            client.post("/api/v1/channels", json=channel_body, headers=headers(owner)),
            422,
            "SOURCE_ACCESS_FAILED",
        )
        client.cookies.set("haejwo_session", outsider)
        assert_error(
            client.get(f"/api/v1/deletions/{deletion['id']}"),
            404,
            "RESOURCE_NOT_FOUND",
        )
        client.cookies.set("haejwo_session", owner)
        status = client.get(f"/api/v1/deletions/{deletion['id']}")
        assert (
            assert_success("/deletions/{deletion_id}", "get", status)["id"]
            == deletion["id"]
        )
        with runtime.engine.begin() as connection:
            unit_of_work = UnitOfWork(connection)
            assert (
                unit_of_work.get("integrations", integration_id)["status"]
                == "disconnected"
            )
            assert (
                unit_of_work.get("channel_destinations", channel["id"])["enabled"]
                is False
            )
            device = unit_of_work.add(
                "devices", user_id=ids["author"], last_seen_at=unit_of_work.timestamp
            )
            source = unit_of_work.add(
                "sources",
                user_id=ids["author"],
                kind="pc",
                purpose="input",
                device_id=device["id"],
                locator="test-folder",
                status="active",
            )
        source_path = f"/api/v1/sources/{source['id']}/disconnect"
        owner_sources = assert_success("/sources", "get", client.get("/api/v1/sources"))
        assert source["id"] in {item["id"] for item in owner_sources["items"]}
        client.cookies.set("haejwo_session", outsider)
        outsider_sources = assert_success(
            "/sources", "get", client.get("/api/v1/sources")
        )
        assert source["id"] not in {item["id"] for item in outsider_sources["items"]}
        assert_error(
            client.post(
                source_path,
                json={"delete_collected_data": False},
                headers=headers(outsider),
            ),
            404,
            "RESOURCE_NOT_FOUND",
        )
        client.cookies.set("haejwo_session", owner)
        assert_error(
            client.post(
                source_path,
                json={"delete_collected_data": True},
                headers=headers(owner),
            ),
            409,
            "INVALID_STATE",
        )
        response = client.post(
            source_path, json={"delete_collected_data": False}, headers=headers(owner)
        )
        assert_success("/sources/{source_id}/disconnect", "post", response, 202)
        with runtime.engine.begin() as connection:
            assert (
                UnitOfWork(connection).get("sources", source["id"])["status"]
                == "disconnected"
            )


def test_Slack_인증은_일회용_state를_검증하고_다시_사용하지_못한다(
    clients, redis_url, monkeypatch
):
    import httpx2

    app, runtime, ids = clients
    runtime.config.redis_url = redis_url
    runtime.config.slack_client_id = "fixture-client"
    runtime.config.slack_client_secret = "fixture-secret"
    monkeypatch.setattr(
        httpx2,
        "post",
        lambda *args, **kwargs: SimpleNamespace(
            status_code=200, json=lambda: {"ok": True, "access_token": "test-token"}
        ),
    )
    with runtime.engine.begin() as connection:
        owner = issue_session(UnitOfWork(connection), ids["author"])

    def headers():
        return {
            "Origin": runtime.config.origin,
            "X-CSRF-Token": csrf(runtime.config.session_secret, owner),
            "Idempotency-Key": str(uuid4()),
        }

    with TestClient(app) as client:
        client.cookies.set("haejwo_session", owner)
        started = client.post(
            "/api/v1/integrations/channel/start",
            json={"provider": "slack"},
            headers=headers(),
        )
        data = assert_success("/integrations/channel/start", "post", started)
        assert data["status"] == "authorization_required"
        state = parse_qs(urlsplit(data["authorization_url"]).query)["state"][0]
        callback = {"provider": "slack", "code": "fixture-code", "state": state}
        completed = client.post(
            "/api/v1/integrations/channel/complete", json=callback, headers=headers()
        )
        data = assert_success("/integrations/channel/complete", "post", completed)
        assert data["status"] == "connected"
        replay = client.post(
            "/api/v1/integrations/channel/complete", json=callback, headers=headers()
        )
        assert_error(replay, 400, "OAUTH_STATE_INVALID")

        monkeypatch.setattr(
            httpx2,
            "post",
            lambda *args, **kwargs: SimpleNamespace(
                status_code=200, json=lambda: {"ok": False}
            ),
        )
        started = client.post(
            "/api/v1/integrations/channel/start",
            json={"provider": "slack"},
            headers=headers(),
        )
        data = assert_success("/integrations/channel/start", "post", started)
        state = parse_qs(urlsplit(data["authorization_url"]).query)["state"][0]
        failed = client.post(
            "/api/v1/integrations/channel/complete",
            json={"provider": "slack", "code": "fixture-code", "state": state},
            headers=headers(),
        )
        assert_error(failed, 422, "SOURCE_ACCESS_FAILED")
        assert (
            "SOURCE_ACCESS_FAILED"
            in CONTRACT["paths"]["/integrations/channel/complete"]["post"][
                "x-error-codes"
            ]["422"]
        )
