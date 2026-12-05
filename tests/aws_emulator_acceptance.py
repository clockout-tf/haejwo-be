from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from uuid import uuid4

import boto3
import pytest
from botocore.awsrequest import AWSRequest
from botocore.client import BaseClient
from botocore.httpsession import URLLib3Session

from app.core.config import Config
from app.modules.lifecycle.signing import ManifestSigner
from app.platform.channel_adapter import ChannelAdapter
from app.platform.google_adapter import GoogleAdapter
from app.platform.storage.files import S3Storage, object_key


def _emulator_endpoint() -> str:
    endpoint = os.environ.get("AWS_ENDPOINT_URL", "")
    parsed = urlsplit(endpoint)
    service_overrides = [
        name for name in os.environ if name.startswith("AWS_ENDPOINT_URL_")
    ]
    if (
        parsed.scheme != "https"
        or parsed.hostname not in {"127.0.0.1", "localhost", "::1"}
        or service_overrides
    ):
        pytest.fail("AWS 검증은 HTTPS 로컬 Emulator endpoint만 허용합니다.")
    return endpoint


@pytest.fixture(autouse=True)
def require_local_aws_emulator(monkeypatch: pytest.MonkeyPatch) -> None:
    endpoint = _emulator_endpoint().rstrip("/")
    allowed = urlsplit(endpoint)
    original = BaseClient._make_api_call
    original_send = URLLib3Session.send

    def checked_call(client, operation_name, api_params):
        if client.meta.endpoint_url.rstrip("/") != endpoint:
            pytest.fail("AWS SDK가 지정된 로컬 Emulator 외부로 연결하려고 했습니다.")
        return original(client, operation_name, api_params)

    def checked_send(session, request):
        actual = urlsplit(request.url)
        if (actual.scheme, actual.hostname, actual.port) != (
            allowed.scheme,
            allowed.hostname,
            allowed.port,
        ):
            pytest.fail("AWS SDK가 지정된 로컬 Emulator 외부로 연결하려고 했습니다.")
        return original_send(session, request)

    monkeypatch.setattr(BaseClient, "_make_api_call", checked_call)
    monkeypatch.setattr(URLLib3Session, "send", checked_send)


def test_emulator_외부_실제_SDK_주소를_차단한다() -> None:
    external = boto3.client(
        "s3",
        endpoint_url="https://s3.amazonaws.com",
        region_name="us-east-1",
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )
    with pytest.raises(pytest.fail.Exception, match="로컬 Emulator 외부"):
        external.list_buckets()
    request = AWSRequest(method="GET", url="https://s3.amazonaws.com/").prepare()
    with pytest.raises(pytest.fail.Exception, match="로컬 Emulator 외부"):
        URLLib3Session().send(request)


def test_s3_storage_and_physical_usage() -> None:
    bucket = f"haejwo-aws-acceptance-{uuid4().hex}"
    endpoint = _emulator_endpoint()
    s3 = boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1")
    kms = boto3.client("kms", endpoint_url=endpoint, region_name="us-east-1")
    encryption_key = kms.create_key(KeyUsage="ENCRYPT_DECRYPT")["KeyMetadata"]["KeyId"]
    missing_bucket = f"haejwo-aws-missing-{uuid4().hex}"
    assert (
        S3Storage(missing_bucket, encryption_key, "us-east-1").physical_usage() is None
    )
    s3.create_bucket(Bucket=bucket)
    s3.put_bucket_versioning(
        Bucket=bucket,
        VersioningConfiguration={"Status": "Enabled"},
    )
    storage = S3Storage(bucket, encryption_key, "us-east-1")

    try:
        key = object_key()
        storage.put(key, b"first version")
        storage.put(key, b"second version")
        assert storage.read(key) == b"second version"
        assert key in list(
            storage.old_objects(datetime.now(timezone.utc) + timedelta(minutes=5))
        )

        conditional_key = object_key()
        assert storage.put_if_absent(conditional_key, b"first write") is True
        assert storage.put_if_absent(conditional_key, b"ignored write") is False
        assert storage.read(conditional_key) == b"first write"
        assert storage.read_if_exists(object_key()) is None
        assert storage.physical_usage() == (
            len(b"first version") + len(b"second version") + len(b"first write")
        )

        storage.delete(key)
        storage.delete(conditional_key)
        assert s3.list_object_versions(Bucket=bucket).get("Versions", []) == []
        assert storage.physical_usage() == 0
    finally:
        s3.delete_bucket(Bucket=bucket)


def test_google_and_slack_kms_credentials_and_backup_signature() -> None:
    kms = boto3.client(
        "kms", endpoint_url=_emulator_endpoint(), region_name="us-east-1"
    )
    encryption_key = kms.create_key(KeyUsage="ENCRYPT_DECRYPT")["KeyMetadata"]["KeyId"]
    signing_key = kms.create_key(
        KeyUsage="SIGN_VERIFY",
        KeySpec="RSA_2048",
    )["KeyMetadata"]["Arn"]
    config = Config(
        _env_file=None,
        aws_region="us-east-1",
        kms_key_id=encryption_key,
        backup_signing_key_id=signing_key,
        backup_verify_key_ids=signing_key,
    )

    google = GoogleAdapter(config)
    protected_credentials = google.protect_credentials({"refresh_token": "fixture"})
    assert "fixture" not in str(protected_credentials)
    assert google.credentials({"encrypted_credentials": protected_credentials}) == {
        "refresh_token": "fixture"
    }

    channel = ChannelAdapter(config)
    protected_token = channel.protect("fixture-token")
    assert "fixture-token" not in str(protected_token)
    assert channel.token({"encrypted_credentials": protected_token}) == "fixture-token"

    signer = ManifestSigner(config)
    manifest, signature = signer.sign({"fixture": "value"})
    assert signer.verify(manifest, signature) is True
    assert signer.verify(manifest, signature + "invalid") is False
