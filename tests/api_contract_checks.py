"""실제 HTTP 응답을 공식 OpenAPI 계약과 대조한다."""

from typing import Any

from httpx import Response

from app.core.contracts import CONTRACT, SCHEMAS, resolve, validate


def assert_success(
    route: str, method: str, response: Response, status: int = 200
) -> Any:
    assert response.status_code == status, (route, response.text)
    assert response.headers["Cache-Control"] == "no-store"
    payload = response.json()
    assert payload["request_id"] == response.headers["X-Request-ID"]
    definition = CONTRACT["paths"][route][method]["responses"][str(status)]
    schema = resolve(definition)["content"]["application/json"]["schema"]
    validate(schema, payload)
    return payload["data"]


def assert_error(response: Response, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    assert response.headers["Cache-Control"] == "no-store"
    payload = response.json()
    assert payload["error"]["code"] == code
    assert payload["error"]["request_id"] == response.headers["X-Request-ID"]
    validate(SCHEMAS["ErrorResponse"], payload)
