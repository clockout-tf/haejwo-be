"""공식 API의 인증·요청 형식·오류 응답 계약을 검증한다."""

import re
from datetime import datetime, timezone
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from app.bootstrap import ApiRuntime, Runtime
from app.core.config import Config
from app.core.contracts import CONTRACT, SCHEMAS, resolve, validate
from app.core.surface import ApiSurface
from app.main import OPERATIONS, create_app
from app.modules.auth.service import csrf, issue_session
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from scripts.seed import seed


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


def _assert_unimplemented_route(operation, response):
    # #166 구현이 통합되면 이 예외를 제거한다.
    allowed = {"adminLookupMember", "adminAddTeamMember"}
    operation_id = operation["operationId"]
    if operation_id not in allowed or operation_id in OPERATIONS:
        return False
    assert response.status_code == 404, operation_id
    assert response.json()["error"]["code"] == "RESOURCE_NOT_FOUND"
    validate(SCHEMAS["ErrorResponse"], response.json())
    return True


def test_기존_API가_누락되어도_임시_미구현_예외로_처리하지_않는다(
    anonymous_clients, monkeypatch
):
    response = anonymous_clients[ApiSurface.MEMBER].get("/api/v1/not-implemented")
    monkeypatch.delitem(OPERATIONS, "getSettings")
    assert (
        _assert_unimplemented_route({"operationId": "getSettings"}, response) is False
    )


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
                if _assert_unimplemented_route(operation, response):
                    continue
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


def test_API의_필수_조회_조건을_누락하면_입력_오류를_반환한다(anonymous_clients):
    checked = []
    for path, methods in CONTRACT["paths"].items():
        surface = ApiSurface.OPERATOR if path.startswith("/ops/") else ApiSurface.MEMBER
        for method, operation in methods.items():
            if method not in {"get", "post", "put", "patch", "delete"}:
                continue
            if operation.get("security", CONTRACT.get("security")) == []:
                continue
            required = _required_query(operation)
            if not required:
                continue
            url = re.sub(r"\{[^}]+\}", str(UUID(int=1)), "/api/v1" + path)
            for name in required:
                params = {key: value for key, value in required.items() if key != name}
                response = anonymous_clients[surface].request(
                    method.upper(), url, params=params
                )
                if _assert_unimplemented_route(operation, response):
                    continue
                assert response.status_code == 422, (operation["operationId"], name)
                assert response.json()["error"]["code"] == "VALIDATION_ERROR"
                validate(SCHEMAS["ErrorResponse"], response.json())
                checked.append((operation["operationId"], name))
    assert checked


@pytest.fixture
def authenticated_clients(anonymous_clients):
    member_runtime = anonymous_clients[ApiSurface.MEMBER].app.state.runtime
    actor = seed(member_runtime.engine)["author"]
    sessions = {}
    for surface, client in anonymous_clients.items():
        runtime = client.app.state.runtime
        with runtime.engine.begin() as connection:
            session = issue_session(UnitOfWork(connection), actor, surface=surface)
        sessions[surface] = session
        client.cookies.set(
            surface.cookie_name_for(
                test_mode=True, secure=runtime.config.cookie_secure
            ),
            session,
        )
    return anonymous_clients, sessions


def test_인증된_API_변경은_CSRF_검증_실패시_공통_오류를_반환한다(authenticated_clients):
    clients, _ = authenticated_clients
    checked = []
    for path, methods in CONTRACT["paths"].items():
        for method, operation in methods.items():
            if method not in {"post", "put", "patch", "delete"}:
                continue
            if "CSRF_INVALID" not in operation.get("x-error-codes", {}).get("403", []):
                continue
            surface = (
                ApiSurface.OPERATOR if path.startswith("/ops/") else ApiSurface.MEMBER
            )
            url = re.sub(
                r"\{([^}]+)\}",
                lambda match: "0" if match.group(1) == "seq" else str(UUID(int=1)),
                "/api/v1" + path,
            )
            runtime = clients[surface].app.state.runtime
            response = clients[surface].request(
                method.upper(),
                url,
                params=_required_query(operation),
                headers={"Origin": runtime.config.origin},
            )
            if _assert_unimplemented_route(operation, response):
                continue
            assert response.status_code == 403, operation["operationId"]
            assert response.json()["error"]["code"] == "CSRF_INVALID", operation[
                "operationId"
            ]
            assert response.headers["Cache-Control"] == "no-store"
            assert (
                response.json()["error"]["request_id"]
                == response.headers["X-Request-ID"]
            )
            validate(SCHEMAS["ErrorResponse"], response.json())
            checked.append(operation["operationId"])
    assert checked


def test_객체_본문을_받는_API는_잘못된_본문_형식을_거절한다(authenticated_clients):
    clients, sessions = authenticated_clients
    checked = []
    for path, methods in CONTRACT["paths"].items():
        for method, operation in methods.items():
            if method not in {"post", "put", "patch", "delete"}:
                continue
            if operation.get("security", CONTRACT.get("security")) == []:
                continue
            request_body = resolve(operation.get("requestBody", {}))
            media = request_body.get("content", {}).get("application/json", {})
            schema = resolve(media.get("schema", {}))
            if schema.get("type") != "object" or "422" not in operation.get(
                "responses", {}
            ):
                continue
            surface = (
                ApiSurface.OPERATOR if path.startswith("/ops/") else ApiSurface.MEMBER
            )
            runtime = clients[surface].app.state.runtime
            url = re.sub(
                r"\{([^}]+)\}",
                lambda match: "0" if match.group(1) == "seq" else str(UUID(int=1)),
                "/api/v1" + path,
            )
            response = clients[surface].request(
                method.upper(),
                url,
                params=_required_query(operation),
                json=[],
                headers={
                    "Origin": runtime.config.origin,
                    "X-CSRF-Token": csrf(
                        runtime.config.session_secret, sessions[surface]
                    ),
                    "Idempotency-Key": str(UUID(int=2)),
                },
            )
            if _assert_unimplemented_route(operation, response):
                continue
            assert response.status_code == 422, (
                operation["operationId"],
                response.status_code,
            )
            assert response.json()["error"]["code"] == "VALIDATION_ERROR", operation[
                "operationId"
            ]
            validate(SCHEMAS["ErrorResponse"], response.json())
            checked.append(operation["operationId"])
    assert checked


def test_API별_오류_코드와_상태는_공통_계약에_등록되어_있다():
    catalog = CONTRACT["x-error-catalog"]
    checked = 0
    for methods in CONTRACT["paths"].values():
        for operation in methods.values():
            if not isinstance(operation, dict) or "operationId" not in operation:
                continue
            for status, codes in operation.get("x-error-codes", {}).items():
                assert status in operation["responses"], operation["operationId"]
                response = resolve(operation["responses"][status])
                assert "application/json" in response.get("content", {})
                for code in codes:
                    assert code in catalog, (operation["operationId"], code)
                    assert int(status) in catalog[code]["http_statuses"], (
                        operation["operationId"],
                        code,
                        status,
                    )
                    checked += 1
    assert checked


def test_API의_UUID_경로에_잘못된_식별자를_넣으면_입력_오류를_반환한다(
    anonymous_clients,
):
    checked = []
    for path, methods in CONTRACT["paths"].items():
        if not re.search(r"\{[^}]+_id\}", path):
            continue
        surface = ApiSurface.OPERATOR if path.startswith("/ops/") else ApiSurface.MEMBER
        invalid_path = re.sub(r"\{[^}]+_id\}", "invalid-uuid", path, count=1)
        url = re.sub(
            r"\{([^}]+)\}",
            lambda match: "0" if match.group(1) == "seq" else str(UUID(int=1)),
            "/api/v1" + invalid_path,
        )
        for method, operation in methods.items():
            if method not in {"get", "post", "put", "patch", "delete"}:
                continue
            response = anonymous_clients[surface].request(method.upper(), url)
            if _assert_unimplemented_route(operation, response):
                continue
            assert response.status_code == 422, (
                operation["operationId"],
                response.status_code,
            )
            assert response.json()["error"]["code"] == "VALIDATION_ERROR"
            assert response.headers["Cache-Control"] == "no-store"
            validate(SCHEMAS["ErrorResponse"], response.json())
            checked.append(operation["operationId"])
    assert checked
