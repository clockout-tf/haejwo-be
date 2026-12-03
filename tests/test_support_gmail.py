"""운영 Gmail 발송에서 확정 실패와 결과 불명확을 구분한다."""

import base64
import json
from email import policy
from email.parser import BytesParser

import httpx2
import pytest

from app.core.config import Config
from app.core.exceptions import AppError
from app.platform.support_gmail import SupportGmail


def gmail(tmp_path):
    credentials = tmp_path / "support-credentials.json"
    credentials.write_text(
        json.dumps(
            {
                "client_id": "test-client",
                "client_secret": "test-secret",
                "refresh_token": "test-refresh",
            }
        )
    )
    return SupportGmail(
        Config(
            _env_file=None,
            app_env="development",
            support_gmail_credentials_file=str(credentials),
            support_gmail_sender="support@example.test",
        )
    )


def test_운영계정으로_답변내용만_메일에담아발송한다(tmp_path, monkeypatch):
    adapter = gmail(tmp_path)
    requests = []

    def post(url, **kwargs):
        requests.append((url, kwargs))
        if url.endswith("/token"):
            return httpx2.Response(200, json={"access_token": "test-access"})
        return httpx2.Response(200, json={"id": "test-message"})

    monkeypatch.setattr(httpx2, "post", post)
    token = adapter.access_token()
    assert (
        adapter.send(token, "member@example.test", "문의 답변입니다.") == "test-message"
    )
    message = BytesParser(policy=policy.default).parsebytes(
        base64.urlsafe_b64decode(requests[1][1]["json"]["raw"])
    )
    assert message["From"] == "support@example.test"
    assert message["To"] == "member@example.test"
    assert message.get_body().get_content().strip() == "문의 답변입니다."
    assert requests[1][1]["headers"]["Authorization"] == "Bearer test-access"


@pytest.mark.parametrize(
    ("response", "expected", "external_result"),
    [
        (httpx2.Response(503), "RESULT_UNKNOWN", "unknown"),
        (httpx2.Response(200, json={}), "RESULT_UNKNOWN", "unknown"),
        (httpx2.Response(403), "OAUTH_SCOPE_REQUIRED", "confirmed_failure"),
        (httpx2.Response(429), "PROVIDER_RATE_LIMIT", "confirmed_failure"),
    ],
)
def test_메일발송응답의_확정실패와불명확을구분한다(
    tmp_path, monkeypatch, response, expected, external_result
):
    monkeypatch.setattr(httpx2, "post", lambda *args, **kwargs: response)
    with pytest.raises(AppError) as error:
        gmail(tmp_path).send("test-token", "member@example.test", "답변")
    assert error.value.info["code"] == expected
    assert error.value.info["external_result"] == external_result


def test_테스트환경에서는_실제운영계정에연결하지않는다(monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError("실제 연결이 발생했습니다.")

    monkeypatch.setattr(httpx2, "post", unexpected)
    adapter = SupportGmail(
        Config(_env_file=None, app_env="test", use_test_adapters=True)
    )
    with pytest.raises(AppError) as error:
        adapter.access_token()
    assert error.value.info["code"] == "OAUTH_SCOPE_REQUIRED"


@pytest.mark.parametrize(
    ("exception", "code", "external_result"),
    [
        (httpx2.ConnectTimeout("test"), "INTEGRATION_UNAVAILABLE", "not_started"),
        (httpx2.ReadTimeout("test"), "RESULT_UNKNOWN", "unknown"),
    ],
)
def test_발송연결실패와_응답을받지못한경우를구분한다(
    tmp_path, monkeypatch, exception, code, external_result
):
    def fail(*args, **kwargs):
        raise exception

    monkeypatch.setattr(httpx2, "post", fail)
    with pytest.raises(AppError) as error:
        gmail(tmp_path).send("test-token", "member@example.test", "답변")
    assert error.value.info["code"] == code
    assert error.value.info["external_result"] == external_result


def test_교체된갱신토큰을_저장하지못하면_발송을시작하지않는다(tmp_path, monkeypatch):
    response = httpx2.Response(
        200, json={"access_token": "test-access", "refresh_token": "new-refresh"}
    )
    monkeypatch.setattr(httpx2, "post", lambda *args, **kwargs: response)
    with pytest.raises(AppError) as error:
        gmail(tmp_path).access_token()
    assert error.value.info["code"] == "OAUTH_SCOPE_REQUIRED"
