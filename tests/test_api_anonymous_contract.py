"""공식 계약의 보호된 API는 비로그인 요청을 차단한다."""

import re
from datetime import datetime, timezone
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from app.bootstrap import ApiRuntime, Runtime
from app.core.config import Config
from app.core.contracts import CONTRACT, SCHEMAS, resolve, validate
from app.core.surface import ApiSurface
from app.main import create_app
from app.platform.database.schema import metadata


@pytest.fixture
def anonymous_clients(postgres_database_url, tmp_path, validate_pdf_test_fonts):
    clients = {}
    runtimes = []
    regular, bold = validate_pdf_test_fonts
    for surface in ApiSurface:
        config = Config(
            _env_file=None,
            app_env="test",
            api_surface=surface,
            use_test_adapters=True,
            cookie_secure=False,
            database_url=postgres_database_url,
            document_index_backend="memory",
            storage_dir=tmp_path / "storage",
            session_secret="anonymous-contract-test-secret",
            pdf_font_regular=regular,
            pdf_font_bold=bold,
        )
        runtime = (
            ApiRuntime(config) if surface is ApiSurface.OPERATOR else Runtime(config)
        )
        metadata.create_all(runtime.engine)
        app = create_app(config)
        app.state.runtime = runtime
        clients[surface] = TestClient(app)
        runtimes.append(runtime)
    yield clients
    for client in clients.values():
        client.close()
    for runtime in runtimes:
        runtime.telemetry.shutdown()
        runtime.engine.dispose()


def _required_query(operation):
    values = {}
    for parameter in operation.get("parameters", []):
        parameter = resolve(parameter)
        if parameter.get("in") != "query" or not parameter.get("required"):
            continue
        schema = parameter.get("schema", {})
        if schema.get("enum"):
            value = schema["enum"][0]
        elif schema.get("format") == "uuid":
            value = str(UUID(int=1))
        elif schema.get("format") == "date-time":
            value = datetime(2026, 1, 1, tzinfo=timezone.utc).isoformat()
        elif schema.get("type") == "integer":
            value = max(schema.get("minimum", 0), 0)
        else:
            value = "가나다"
        values[parameter["name"]] = value
    return values


def test_보호된_API는_비로그인_요청에_공통_인증_오류를_반환한다(anonymous_clients):
    checked = []
    for path, methods in CONTRACT["paths"].items():
        for method, operation in methods.items():
            if method not in {"get", "post", "put", "patch", "delete"}:
                continue
            if operation.get("security", CONTRACT.get("security")) == []:
                continue
            url = re.sub(
                r"\{([^}]+)\}",
                lambda match: "0" if match.group(1) == "seq" else str(UUID(int=1)),
                "/api/v1" + path,
            )
            for surface, client in anonymous_clients.items():
                if not surface.allows(path):
                    continue
                response = client.request(
                    method.upper(), url, params=_required_query(operation)
                )
                operation_id = operation["operationId"]
                assert response.status_code == 401, (
                    surface,
                    operation_id,
                    response.status_code,
                )
                assert response.json()["error"]["code"] == "AUTH_REQUIRED", operation_id
                assert response.headers["Cache-Control"] == "no-store"
                assert (
                    response.json()["error"]["request_id"]
                    == response.headers["X-Request-ID"]
                )
                validate(SCHEMAS["ErrorResponse"], response.json())
                checked.append((surface, operation_id))
    assert checked
