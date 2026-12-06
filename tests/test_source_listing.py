"""입력·저장 위치 조회의 PostgreSQL HTTP 회귀 테스트."""

from pathlib import Path

from fastapi.testclient import TestClient

from app.core.config import Config
from app.main import create_app
from app.modules.auth.service import csrf, issue_session
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from scripts.seed import seed


def test_같은_Drive_폴더를_다시_등록하면_새_등록만_조회한다(
    postgres_database_url: str, tmp_path: Path
) -> None:
    config = Config(
        _env_file=None,
        app_env="test",
        use_test_adapters=True,
        database_url=postgres_database_url,
        document_index_backend="memory",
        storage_dir=tmp_path / "storage",
        session_secret="test-secret",
        origin="http://testserver",
    )
    app = create_app(config)
    with TestClient(app) as client:
        engine = app.state.runtime.engine
        metadata.create_all(engine)
        users = seed(engine)
        owner = users["author"]
        with engine.begin() as connection:
            work = UnitOfWork(connection)
            integration = work.one("integrations", user_id=owner, provider="google")
            drive = {
                "kind": "drive",
                "purpose": "input",
                "integration_id": integration["id"],
                "locator": "test-folder",
            }
            old = work.add("sources", user_id=owner, status="disconnected", **drive)
            device = work.add("devices", user_id=owner, last_seen_at=work.timestamp)
            pc = work.add(
                "sources",
                user_id=owner,
                kind="pc",
                purpose="input",
                device_id=device["id"],
                locator="pc-folder-handle",
                status="disconnected",
            )
            token = issue_session(work, owner)
            outsider = issue_session(work, users["outsider"])
        client.cookies.set("haejwo_session", outsider)
        denied = client.post(
            "/api/v1/sources",
            headers={
                "Origin": config.origin,
                "X-CSRF-Token": csrf(config.session_secret, outsider),
                "Idempotency-Key": "other-users-integration",
            },
            json=drive,
        )
        assert denied.status_code == 404
        assert denied.json()["error"]["code"] == "RESOURCE_NOT_FOUND"
        client.cookies.set("haejwo_session", token)
        with engine.begin() as connection:
            UnitOfWork(connection).change(
                "integrations", {"id": integration["id"]}, granted_scopes=[]
            )
        missing_scope = client.post(
            "/api/v1/sources",
            headers={
                "Origin": config.origin,
                "X-CSRF-Token": csrf(config.session_secret, token),
                "Idempotency-Key": "missing-drive-scope",
            },
            json=drive,
        )
        assert missing_scope.status_code == 403
        assert missing_scope.json()["error"]["code"] == "OAUTH_SCOPE_REQUIRED"
        with engine.begin() as connection:
            UnitOfWork(connection).change(
                "integrations",
                {"id": integration["id"]},
                granted_scopes=integration["granted_scopes"],
            )
        registered = client.post(
            "/api/v1/sources",
            headers={
                "Origin": config.origin,
                "X-CSRF-Token": csrf(config.session_secret, token),
                "Idempotency-Key": "register-drive-folder-again",
            },
            json=drive,
        )
        assert registered.status_code == 201, registered.text
        new = registered.json()["data"]

        first = client.get("/api/v1/sources", params={"limit": 1})
        assert first.status_code == 200, first.text
        first_page = first.json()["data"]
        assert first_page["next_cursor"]
        second = client.get(
            "/api/v1/sources",
            params={"limit": 1, "cursor": first_page["next_cursor"]},
        )
        assert second.status_code == 200, second.text
        second_page = second.json()["data"]
        listed = first_page["items"] + second_page["items"]
        assert {row["id"] for row in listed} == {pc["id"], new["id"]}
        assert second_page["next_cursor"] is None
        with engine.begin() as connection:
            assert UnitOfWork(connection).get("sources", old["id"])["status"] == (
                "disconnected"
            )
