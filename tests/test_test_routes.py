"""테스트 전용 경로의 노출 범위와 접근 권한을 확인한다."""

from types import SimpleNamespace
from uuid import uuid4

import sqlalchemy as sa
from fastapi.testclient import TestClient

from app.core.config import Config
from app.main import create_app
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from app.platform.observability import Telemetry


def test_테스트_경로는_테스트_환경과_전용_키에서만_사용한다(postgres_database_url):
    engine = sa.create_engine(postgres_database_url)
    metadata.create_all(engine)
    user_id = str(uuid4())
    email = f"{user_id}@example.test"
    telemetry = None
    try:
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            u.add(
                "users",
                id=user_id,
                google_sub=f"test-route-{user_id}",
                email=email,
                display_name="테스트 사용자",
                status="active",
                state_version=1,
            )
            u.add(
                "users",
                google_sub=f"non-test-{user_id}",
                email="other@example.com",
                display_name="일반 사용자",
                status="active",
                state_version=1,
            )
        config = Config(
            _env_file=None,
            app_env="test",
            use_test_adapters=True,
            test_login_key="test-only-key",
            test_run_id="haejwo-e2e-123456789012",
        )
        app = create_app(config)
        telemetry = Telemetry(config)
        app.state.runtime = SimpleNamespace(engine=engine, telemetry=telemetry)
        client = TestClient(app)
        assert client.get("/test/isolation").status_code == 403
        assert client.post("/test/session", params={"email": email}).status_code == 403
        headers = {"X-Test-Key": "test-only-key"}
        assert client.get("/test/isolation", headers=headers).json() == {
            "run_id": "haejwo-e2e-123456789012"
        }
        response = client.post(
            "/test/session", params={"email": email}, headers=headers
        )
        assert response.status_code == 200
        assert response.json()["user_id"] == user_id
        assert response.cookies.get("haejwo_session")
        assert (
            client.post(
                "/test/session", params={"email": "other@example.com"}, headers=headers
            ).status_code
            == 404
        )
        client.close()
    finally:
        if telemetry:
            telemetry.shutdown()
        engine.dispose()

    for environment, use_test_adapters in (("production", False), ("test", False)):
        app = create_app(
            Config(
                _env_file=None, app_env=environment, use_test_adapters=use_test_adapters
            )
        )
        assert all(
            route.path not in {"/test/session", "/test/isolation"}
            for route in app.routes
        )
