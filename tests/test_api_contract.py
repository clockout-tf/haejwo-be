import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.config import Config
from app.core.contracts import CONTRACT, SCHEMAS, validate
from app.core.exceptions import AppError
from app.core.surface import ApiSurface
from app.main import OPERATIONS, create_app
from app.modules.auth.service import me
from app.modules.lifecycle.deletion import preview_response
from app.platform.observability import Telemetry


class UserStore:
    def __init__(self, user):
        self.user = user

    def get(self, table, row_id):
        assert table == "users"
        return self.user

    def rows(self, table, **filters):
        assert table == "org_memberships"
        return []

    def one(self, table, **filters):
        assert table == "service_operator_grants"
        return None


def test_최신_api_계약의_서비스_운영_경로를_모두_구현한다():
    spec = create_app(Config(_env_file=None, api_surface=ApiSurface.OPERATOR)).openapi()
    operation_ids = {
        operation["operationId"]
        for methods in spec["paths"].values()
        for operation in methods.values()
        if "operationId" in operation
    }

    assert spec["info"]["version"] == CONTRACT["info"]["version"]
    assert (
        "getOpsUserAiUsage"
        == CONTRACT["paths"]["/ops/users/{user_id}/ai-usage"]["get"]["operationId"]
    )
    assert {
        "createOpsTeam",
        "getOpsUsage",
        "getOpsUserAiUsage",
        "listOpsTeams",
        "retireOpsTeam",
        "setOpsMembership",
        "listOpsTeamMembers",
        "lookupOpsUser",
    } <= operation_ids


def test_최신_api_계약에_팀관리자_구성원_경로를_반영한다():
    spec = create_app(Config(_env_file=None, api_surface=ApiSurface.MEMBER)).openapi()
    operation_ids = {
        operation["operationId"]
        for methods in spec["paths"].values()
        for operation in methods.values()
        if "operationId" in operation
    }
    assert {"adminLookupMember", "adminAddTeamMember"} <= operation_ids
    all_operations = [
        operation
        for methods in CONTRACT["paths"].values()
        for operation in methods.values()
        if isinstance(operation, dict) and "operationId" in operation
    ]
    assert len(all_operations) == 197
    assert "resumeCompanyRun" in operation_ids


def test_본인_닉네임_조회는_실제로_발생하는_오류만_계약한다():
    operation = CONTRACT["paths"]["/me/nickname"]["get"]

    assert operation["x-error-codes"] == {
        "401": ["AUTH_REQUIRED", "SESSION_EXPIRED"],
        "404": ["RESOURCE_NOT_FOUND"],
    }
    assert {"401", "404"} <= operation["responses"].keys()
    assert "409" not in operation["responses"]
    assert "422" not in operation["responses"]


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("delete", "/channels/{channel_id}"),
        ("patch", "/documents/{document_id}/tracking"),
        ("post", "/received-reports/{recipient_id}/view"),
        ("post", "/received-reports/{recipient_id}/confirm"),
        ("post", "/confirmations/{confirmation_id}/correction-requests"),
        ("post", "/admin/organizations/{org_id}/alert-exclusions"),
        ("post", "/report-revisions/{revision_id}/backups"),
    ],
)
def test_별도_상태_충돌이_없는_API는_중복_요청_충돌만_명시한다(method, path):
    errors = CONTRACT["paths"][path][method]["x-error-codes"]["409"]
    assert errors == ["IDEMPOTENCY_CONFLICT"]


def test_종료된_일반_알림의_확인_차단_오류는_계약에_유지한다():
    errors = CONTRACT["paths"]["/requests/{request_id}/acknowledge"]["post"][
        "x-error-codes"
    ]["409"]
    assert "INVALID_STATE" in errors
    assert "IDEMPOTENCY_CONFLICT" in errors


def test_운영_Google_콜백은_303_리다이렉트_응답을_계약한다():
    responses = CONTRACT["paths"]["/ops/auth/google/callback"]["get"]["responses"]

    assert "303" in responses
    assert "200" not in responses
    assert "Location" in responses["303"]["headers"]
    assert "Set-Cookie" in responses["303"]["headers"]


def test_Google_로그인_취소는_검증된_303_리다이렉트로_계약한다():
    operation = CONTRACT["paths"]["/auth/google/callback"]["get"]
    response = operation["responses"]["303"]

    assert "error=access_denied" in operation["description"]
    assert "oauth=cancelled" in operation["description"]
    assert "OAUTH_STATE_INVALID" in operation["x-error-codes"]["400"]
    assert "OAUTH_STATE_INVALID" in operation["x-ui-error-action"]
    assert "oauth=cancelled" in operation["x-ui-error-action"]
    assert "oauth=cancelled" in response["description"]
    assert "Location" in response["headers"]
    assert "세션 쿠키를 발급하지 않는다" in response["description"]


def test_sse_입장_429_및_503_응답은_상태_본문_헤더_계약을_노출한다():
    spec = create_app(Config(_env_file=None)).openapi()
    events = spec["paths"]["/api/v1/events"]["get"]

    assert events["x-error-codes"]["429"] == [
        "REQUEST_RATE_LIMIT",
        "SSE_CONNECTION_LIMIT",
    ]
    assert events["x-error-codes"]["503"] == ["SSE_ADMISSION_UNAVAILABLE"]
    rate_limit = spec["components"]["responses"]["Error429RetryAfter"]
    assert rate_limit["description"] == "검색 또는 SSE 입장 요청 한도 초과"
    assert rate_limit["headers"]["Retry-After"]["required"] is True
    assert rate_limit["headers"]["Retry-After"]["schema"]["pattern"] == ("^[0-9]+$")
    assert rate_limit["content"]["application/json"]["schema"]["$ref"] == (
        "#/components/schemas/ErrorResponse"
    )


def test_가입자_조회는_공통_429_retry_after와_redis_장애_503을_계약한다():
    spec = create_app(Config(_env_file=None)).openapi()
    paths = spec["paths"]
    for path, method in (
        ("/api/v1/reviewers/lookup", "get"),
        ("/api/v1/admin/organizations/{org_id}/members/lookup", "post"),
    ):
        operation = paths[path][method]
        assert operation["x-error-codes"]["429"] == ["REQUEST_RATE_LIMIT"]
        assert operation["x-error-codes"]["503"] == ["LOOKUP_ADMISSION_UNAVAILABLE"]
        assert operation["responses"]["429"]["$ref"] == (
            "#/components/responses/Error429RetryAfter"
        )
        assert operation["responses"]["503"]["$ref"] == (
            "#/components/responses/Error503"
        )
    assert "LOOKUP_ADMISSION_UNAVAILABLE" in spec["x-error-catalog"]


@pytest.mark.parametrize("surface", list(ApiSurface))
def test_실제_api_경로와_http_메서드는_공개된_openapi와_일치한다(surface):
    app = create_app(Config(_env_file=None, api_surface=surface))
    registered = {
        (route.path, method.lower(), route.operation_id)
        for route in app.routes
        if getattr(route, "path", "").startswith("/api/v1/")
        for method in route.methods
    }
    published = {
        (path, method, operation["operationId"])
        for path, methods in app.openapi()["paths"].items()
        for method, operation in methods.items()
        if method in {"get", "post", "put", "patch", "delete"}
    }
    source_implemented = {
        ("/api/v1" + path, method, operation["operationId"])
        for path, methods in CONTRACT["paths"].items()
        if surface.allows(path)
        for method, operation in methods.items()
        if method in {"get", "post", "put", "patch", "delete"}
        and operation["operationId"]
        in OPERATIONS.keys() | {"logout", "logoutOps", "streamEvents"}
    }
    assert registered == published == source_implemented


def test_저장량_계약은_다중_팀_사용량과_미확인_물리_용량을_구분한다():
    size = {"used_bytes": 100, "reserved_bytes": 20}
    team = {
        "scope": "team",
        "as_of": "2026-12-01T12:00:00Z",
        "org_id": str(uuid4()),
        "single_team": size,
        "multi_team": size,
    }
    service = {
        "scope": "service",
        "as_of": "2026-12-01T12:00:00Z",
        "storage": size,
        "physical": {"status": "unavailable", "bytes": None, "as_of": None},
    }

    validate(SCHEMAS["OpsUsage"], team)
    validate(SCHEMAS["OpsUsage"], service)
    with pytest.raises(AppError):
        validate(
            SCHEMAS["OpsUsage"], {k: v for k, v in team.items() if k != "multi_team"}
        )
    with pytest.raises(AppError):
        validate(
            SCHEMAS["OpsUsage"],
            {**service, "physical": {**service["physical"], "bytes": 0}},
        )


def test_문서_추적_사유와_성공_시각은_응답에만_포함된다():
    document = {
        "id": str(uuid4()),
        "title": "원본",
        "latest_version_id": None,
        "source_id": None,
        "tracked": True,
        "tracking_reason": None,
        "last_successful_check_at": None,
    }
    validate(SCHEMAS["Document"], document)
    limited = {
        **document,
        "tracking_reason": "pc_offline",
        "last_successful_check_at": "2026-11-30T01:00:00Z",
    }
    validate(SCHEMAS["DocumentList"], {"items": [limited], "next_cursor": None})
    for field in ("tracking_reason", "last_successful_check_at"):
        with pytest.raises(AppError):
            validate(
                SCHEMAS["Document"], {k: v for k, v in document.items() if k != field}
            )
        with pytest.raises(AppError):
            validate(SCHEMAS["TrackInput"], {"tracked": True, field: limited[field]})


def test_user_response_satisfies_current_contract():
    user = {
        "id": str(uuid4()),
        "display_name": "테스트 사용자",
        "email": "user@example.test",
        "status": "active",
        "state_version": 0,
    }

    result = me(UserStore(user), user["id"], "Asia/Seoul")

    assert result["is_service_admin"] is False
    validate(SCHEMAS["User"], result)


def test_app_error_response_matches_current_contract():
    assert "VALIDATION_ERROR" in CONTRACT["x-error-catalog"]
    app = create_app(Config(_env_file=None))
    handler = app.exception_handlers[AppError]
    error = AppError("VALIDATION_ERROR", 422)

    response = asyncio.run(handler(SimpleNamespace(scope={}), error))
    payload = json.loads(response.body)

    assert response.status_code == 422
    assert response.headers["cache-control"] == "no-store"
    validate(SCHEMAS["ErrorResponse"], payload)


def test_없는_api_경로는_공통_오류_형식으로_응답한다():
    config = Config(_env_file=None)
    app = create_app(config)
    app.state.runtime = SimpleNamespace(telemetry=Telemetry(config))

    response = TestClient(app).get("/api/v1/없는-경로")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "RESOURCE_NOT_FOUND"
    assert response.json()["error"]["request_id"] == response.headers["X-Request-ID"]
    validate(SCHEMAS["ErrorResponse"], response.json())


@pytest.mark.parametrize(
    ("surface", "path", "allowed"),
    [
        (ApiSurface.MEMBER, "/api/v1/auth/google/start", {"POST"}),
        (ApiSurface.MEMBER, "/api/v1/settings/absences", {"GET", "POST"}),
        (ApiSurface.MEMBER, f"/api/v1/recordings/{uuid4()}/chunks/0", {"PUT"}),
        (ApiSurface.OPERATOR, "/api/v1/ops/teams", {"GET", "POST"}),
    ],
)
def test_허용되지_않은_메서드는_공통_오류와_전체_허용_메서드를_반환한다(
    surface, path, allowed
):
    config = Config(_env_file=None, api_surface=surface)
    app = create_app(config)
    app.state.runtime = SimpleNamespace(telemetry=Telemetry(config))

    response = TestClient(app).delete(path)

    assert response.status_code == 405
    assert {
        method.strip() for method in response.headers["Allow"].split(",")
    } == allowed
    assert response.headers["Cache-Control"] == "no-store"
    error = response.json()["error"]
    assert error["code"] == "METHOD_NOT_ALLOWED"
    assert error["origin"] == "backend"
    assert error["resolution_owner"] == "undetermined"
    assert error["retryable"] is False
    assert error["request_id"] == response.headers["X-Request-ID"]
    validate(SCHEMAS["ErrorResponse"], response.json())


@pytest.mark.parametrize(
    ("surface", "path"),
    [
        (ApiSurface.MEMBER, "/api/v1/ops/teams"),
        (ApiSurface.OPERATOR, "/api/v1/settings/absences"),
    ],
)
def test_다른_서버에서만_제공하는_경로는_405가_아닌_404를_반환한다(surface, path):
    config = Config(_env_file=None, api_surface=surface)
    app = create_app(config)
    app.state.runtime = SimpleNamespace(telemetry=Telemetry(config))

    response = TestClient(app).delete(path)

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "RESOURCE_NOT_FOUND"


def test_api가_아닌_경로의_메서드_오류는_기존_응답을_유지한다():
    config = Config(_env_file=None)
    app = create_app(config)
    app.state.runtime = SimpleNamespace(telemetry=Telemetry(config))
    app.add_api_route("/outside-api", lambda: {}, methods=["GET"])

    response = TestClient(app).post("/outside-api")

    assert response.status_code == 405
    assert response.headers["Allow"] == "GET"
    assert response.json() == {"detail": "Method Not Allowed"}


def test_405_라우팅_오류는_openapi_공통_계약으로_정의된다():
    error = CONTRACT["x-routing-error-responses"]["method_not_allowed"]
    response = CONTRACT["components"]["responses"]["Error405"]

    assert error["status"] == 405
    assert error["code"] == "METHOD_NOT_ALLOWED"
    assert CONTRACT["x-error-catalog"][error["code"]]["http_statuses"] == [405]
    assert set(CONTRACT["x-error-catalog"][error["code"]]["resolution_owner"]) <= set(
        SCHEMAS["Error"]["properties"]["resolution_owner"]["enum"]
    )
    assert CONTRACT["x-error-catalog"][error["code"]]["resolution_owner"] == [
        "undetermined"
    ]
    assert response["headers"]["Allow"]["required"] is True
    assert response["content"]["application/json"]["schema"]["$ref"] == (
        "#/components/schemas/ErrorResponse"
    )


def test_일반_삭제_미리보기는_계약의_필수_팀_목록을_포함한다():
    store = SimpleNamespace(rows=lambda *args, **kwargs: [])
    row = {
        "id": str(uuid4()),
        "scope": "source_only",
        "impact_digest": "0" * 64,
    }

    response = preview_response(store, row)

    assert response["last_admin_teams"] == []
    validate(SCHEMAS["DeleteImpact"], response)


def test_요청_검증과_인증_오류는_공통_오류_형식으로_응답한다():
    config = Config(_env_file=None, app_env="test")
    app = create_app(config)
    app.state.runtime = SimpleNamespace(telemetry=Telemetry(config))
    client = TestClient(app)

    invalid = client.post("/api/v1/auth/google/start", json={"unexpected": True})
    unauthenticated = client.post("/api/v1/deletions/preview", json={})

    for response, status, code in (
        (invalid, 422, "VALIDATION_ERROR"),
        (unauthenticated, 401, "AUTH_REQUIRED"),
    ):
        assert response.status_code == status
        assert response.json()["error"]["code"] == code
        assert (
            response.json()["error"]["request_id"] == response.headers["X-Request-ID"]
        )
        validate(SCHEMAS["ErrorResponse"], response.json())
