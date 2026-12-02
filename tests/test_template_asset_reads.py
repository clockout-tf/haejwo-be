"""S3 template read failures become safe, policy-aware job errors."""

import hashlib

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError, NoCredentialsError

from app.core.exceptions import AppError
from app.modules.settings.template_assets import TemplateAsset, verify_template_assets

DATA = b"synthetic template source"
ASSETS = (
    TemplateAsset(
        "markdown",
        "system/templates/test_report/v1/template.md",
        hashlib.sha256(DATA).hexdigest(),
        len(DATA),
    ),
    TemplateAsset(
        "docx",
        "system/templates/test_report/v1/template.docx",
        hashlib.sha256(DATA).hexdigest(),
        len(DATA),
    ),
)


class FailingStorage:
    def __init__(self, error):
        self.error = error

    def read(self, key):
        raise self.error


def _client_error(code: str, status: int) -> ClientError:
    return ClientError(
        {
            "Error": {"Code": code, "Message": "synthetic provider message"},
            "ResponseMetadata": {"HTTPStatusCode": status},
        },
        "GetObject",
    )


def _verify_fails(error: Exception) -> AppError:
    with pytest.raises(AppError) as raised:
        verify_template_assets(FailingStorage(error), ASSETS)
    return raised.value


def test_s3명시적키없음은_기존양식원본없음오류로매핑한다():
    error = _verify_fails(_client_error("NoSuchKey", 404))

    assert error.status == 409
    assert error.info["code"] == "INVALID_STATE"
    assert error.info["retryable"] is False
    assert error.info["message"] == "양식 원본을 찾을 수 없습니다."


def test_s3접근거부는_재시도하지않는_운영저장소오류로매핑한다():
    error = _verify_fails(_client_error("AccessDenied", 403))

    assert error.status == 503
    assert error.info["code"] == "INTEGRATION_UNAVAILABLE"
    assert error.info["retryable"] is False
    assert error.info["origin"] == "external_service"
    assert error.info["stage"] == "storage"
    assert error.info["resolution_owner"] == "backend"
    assert error.info["message"] == "보고서 양식 원본 저장소에 접근할 수 없습니다."


def test_s3버킷없음은_양식키없음으로_오인하지않는다():
    error = _verify_fails(_client_error("NoSuchBucket", 404))

    assert error.status == 503
    assert error.info["code"] == "INTEGRATION_UNAVAILABLE"
    assert error.info["retryable"] is False
    assert error.info["resolution_owner"] == "backend"


@pytest.mark.parametrize(
    "provider_error",
    [
        _client_error("SlowDown", 503),
        EndpointConnectionError(endpoint_url="https://s3.invalid"),
    ],
    ids=("s3-service-unavailable", "network-unreachable"),
)
def test_s3일시서비스또는네트워크오류는_안전한재시도로표시한다(provider_error):
    error = _verify_fails(provider_error)

    assert error.status == 503
    assert error.info["code"] == "INTEGRATION_UNAVAILABLE"
    assert error.info["retryable"] is True
    assert error.info["external_result"] == "confirmed_failure"
    assert error.info["resolution_owner"] == "backend"


def test_s3자격증명오류는_원문없이_재시도불가로매핑한다():
    error = _verify_fails(NoCredentialsError())

    assert error.status == 503
    assert error.info["code"] == "INTEGRATION_UNAVAILABLE"
    assert error.info["retryable"] is False
    assert "synthetic" not in error.info["message"]
