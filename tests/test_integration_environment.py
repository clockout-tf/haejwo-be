import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import integration_environment
from scripts.integration_environment import (
    create_secret_files,
    read_aws_credentials,
    remove_secret_files,
    validate_secret_path,
)

ROOT = Path(__file__).resolve().parents[1]


def test_선택하지_않은_AWS_프로필은_자격증명_오류에_노출되지_않는다(tmp_path):
    credentials = tmp_path / "credentials"
    credentials.write_text(
        "[other-profile]\n"
        "aws_access_key_id=other-id\n"
        "aws_secret_access_key=other-secret\n"
    )

    with pytest.raises(ValueError) as exc:
        read_aws_credentials(str(credentials), "haejwo-be-test-user")

    assert "other-secret" not in str(exc.value)
    assert str(credentials) not in str(exc.value)


def test_연동_환경은_지정한_AWS_리전과_프로필을_Docker에_전달한다(
    tmp_path, monkeypatch
):
    google = tmp_path / "oauth.json"
    google.write_text(
        json.dumps({"web": {"client_id": "id", "client_secret": "secret"}})
    )
    credentials = tmp_path / "credentials"
    credentials.write_text(
        "[default]\n"
        "aws_access_key_id=default-id\n"
        "aws_secret_access_key=default-secret\n\n"
        "[haejwo-be-test-user]\n"
        "aws_access_key_id=test-id\n"
        "aws_secret_access_key=test-secret\n"
    )
    values = {
        "GOOGLE_OAUTH_JSON_PATH": str(google),
        "INTEGRATION_ORIGIN": "https://example.test",
        "INTEGRATION_S3_BUCKET": "test-bucket",
        "INTEGRATION_KMS_KEY_ID": "test-key",
        "BACKUP_SIGNING_KEY_ID": "arn:aws:kms:eu-west-1:000000000000:key/synthetic-signing-key",
        "BACKUP_VERIFY_KEY_IDS": "arn:aws:kms:eu-west-1:000000000000:key/synthetic-signing-key",
        "INTEGRATION_AWS_CREDENTIALS_FILE": str(credentials),
        "INTEGRATION_AWS_REGION": "eu-west-1",
        "INTEGRATION_AWS_PROFILE": "haejwo-be-test-user",
    }
    captured = {}
    secret_values = {}
    monkeypatch.setattr(integration_environment.sys, "argv", ["script", "up"])
    monkeypatch.setattr(
        integration_environment, "dotenv_values", lambda *a, **k: values
    )
    monkeypatch.setattr(
        integration_environment,
        "create_secret_files",
        lambda _directory, secrets: secret_values.update(secrets),
    )

    def run(*_args, **kwargs):
        captured.update(kwargs["env"])
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(integration_environment.subprocess, "run", run)
    assert integration_environment.main() == 0
    assert captured["INTEGRATION_AWS_REGION"] == "eu-west-1"
    assert captured["INTEGRATION_AWS_PROFILE"] == "haejwo-be-test-user"
    assert captured["BACKUP_SIGNING_KEY_ID"] == (
        "arn:aws:kms:eu-west-1:000000000000:key/synthetic-signing-key"
    )
    assert captured["BACKUP_VERIFY_KEY_IDS"] == (
        "arn:aws:kms:eu-west-1:000000000000:key/synthetic-signing-key"
    )
    assert "[haejwo-be-test-user]" in secret_values["aws_credentials"]
    assert "[default]" not in secret_values["aws_credentials"]
    assert "default-secret" not in secret_values["aws_credentials"]


def test_비밀파일은사용자전용으로만들고_도구가만든파일만정리한다(tmp_path):
    directory = tmp_path / ".local" / "integration-secrets"
    create_secret_files(directory, {"aws_credentials": "synthetic-credential"})
    secret = directory / "aws_credentials"
    assert directory.stat().st_mode & 0o777 == 0o700
    assert secret.stat().st_mode & 0o777 == 0o444
    assert secret.read_text() == "synthetic-credential"

    unrelated = directory / "user-file"
    unrelated.write_text("preserve")
    remove_secret_files(directory)
    assert not secret.exists()
    assert unrelated.read_text() == "preserve"


def test_경로오류의Path_resolve_모킹은즉시복구하고_경로를숨긴다(tmp_path, monkeypatch):
    private_path = str(tmp_path / "private-credential")
    original_resolve = Path.resolve

    def fail_resolution(*_args, **_kwargs):
        raise OSError(private_path)

    with pytest.raises(ValueError) as exc:
        with monkeypatch.context() as scoped:
            scoped.setattr(Path, "resolve", fail_resolution)
            validate_secret_path(private_path, tmp_path)

    assert Path.resolve is original_resolve
    assert private_path not in str(exc.value)
