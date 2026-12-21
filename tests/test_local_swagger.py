import pytest
from fastapi.testclient import TestClient

from app.core.config import Config
from app.core.surface import ApiSurface
from app.main import create_app


@pytest.mark.parametrize("surface", [ApiSurface.MEMBER, ApiSurface.OPERATOR])
def test_테스트_문서는_서버별_등록_경로만_제공한다(surface):
    config = Config(app_env="test", use_test_adapters=True, api_surface=surface)
    app = create_app(config)
    # DB와 외부 서비스 없이 문서 라우트만 검사한다.
    client = TestClient(app.router)
    page = client.get("/docs")
    assert page.status_code == 200
    assert "/openapi.json" in page.text
    schema = client.get("/openapi.json")
    assert schema.status_code == 200
    paths = schema.json()["paths"]
    assert "/api/v1/health" in paths
    assert all(path.startswith("/api/v1/") for path in paths)
    assert all(surface.allows(path.removeprefix("/api/v1")) for path in paths)
    assert ("/api/v1/events" in paths) == (surface is ApiSurface.MEMBER)
    assert ("/api/v1/ops/teams" in paths) == (surface is ApiSurface.OPERATOR)


@pytest.mark.parametrize("env", ["test", "development", "staging", "production"])
def test_테스트_어댑터가_없으면_문서_경로를_등록하지_않는다(env):
    app = create_app(Config(app_env=env, use_test_adapters=False))
    client = TestClient(app.router)
    for path in ("/docs", "/openapi.json", "/redoc", "/docs/oauth2-redirect"):
        assert client.get(path).status_code == 404
