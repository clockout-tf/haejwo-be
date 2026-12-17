import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from scripts import integration_environment
from scripts.integration_environment import (
    create_secret_files,
    prepare_environment,
    read_aws_credentials,
    remove_secret_files,
    validate_secret_path,
    validate_test_origin,
)

ROOT = Path(__file__).resolve().parents[1]


def test_개발_연동_키는_재시작해도_동일하고_외부에_공개되지_않는다(tmp_path):
    path = tmp_path / ".local" / "development-credential-key"
    first = integration_environment.local_integration_key(path)
    assert integration_environment.local_integration_key(path) == first
    assert len(first) >= 32
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700


def test_개발_연동_키의_심볼릭_링크는_차단한다(tmp_path):
    path = tmp_path / "key"
    path.symlink_to(tmp_path / "elsewhere")
    with pytest.raises(ValueError):
        integration_environment.local_integration_key(path)


def test_개발_HTTPS_인증서는_재시작해도_동일하고_비밀키를_보호한다(tmp_path):
    directory = tmp_path / "tls"
    cert, key = integration_environment.development_tls_files(directory)
    assert integration_environment.development_tls_files(directory) == (cert, key)
    assert "BEGIN CERTIFICATE" in cert
    assert "PRIVATE KEY" in key
    assert directory.stat().st_mode & 0o777 == 0o700
    assert (directory / "key.pem").stat().st_mode & 0o077 == 0


def test_AWS_없이_개발_연동_환경을_시작한다(tmp_path, monkeypatch):
    google = tmp_path.parent / "oauth-test.json"
    google.write_text(
        json.dumps({"web": {"client_id": "id", "client_secret": "secret"}})
    )
    monkeypatch.setattr(
        integration_environment,
        "dotenv_values",
        lambda *a, **k: {
            "GOOGLE_OAUTH_JSON_PATH": str(google),
            "INTEGRATION_ORIGIN": "https://localhost:3000",
        },
    )
    monkeypatch.setattr(
        integration_environment,
        "development_tls_files",
        lambda _: ("synthetic-certificate", "synthetic-key"),
    )
    seen = []
    monkeypatch.setattr(
        integration_environment.subprocess,
        "run",
        lambda *a, **k: seen.append((a, k)) or SimpleNamespace(returncode=0),
    )
    assert integration_environment.development_environment(tmp_path, True) == 0
    assert seen and not any("AWS" in key for key in seen[0][1]["env"])
    assert (
        tmp_path / ".local" / "development-secrets" / "local_integration_key"
    ).exists()


def test_연동_설정은_구글_파일과_슬랙_정보를_비밀로_전달한다(tmp_path):
    google = tmp_path / "oauth.json"
    google.write_text(
        json.dumps(
            {"web": {"client_id": "sample-id", "client_secret": "sample-secret"}}
        )
    )
    env = prepare_environment(
        {
            "GOOGLE_OAUTH_JSON_PATH": str(google),
            "SLACK_CLIENT_ID": "slack-id",
            "SLACK_CLIENT_SECRET": "slack-secret",
            "SLACK_BOT_TOKEN": "bot-secret",
            "DISCORD_BOT_TOKEN": "discord-secret",
        }
    )
    assert env == {
        "INTEGRATION_GOOGLE_CLIENT_ID": "sample-id",
        "INTEGRATION_GOOGLE_CLIENT_SECRET": "sample-secret",
        "INTEGRATION_SLACK_CLIENT_ID": "slack-id",
        "INTEGRATION_SLACK_CLIENT_SECRET": "slack-secret",
    }


def test_잘못된_구글_파일은_내용을_노출하지_않는다(tmp_path):
    google = tmp_path / "oauth.json"
    google.write_text("private-secret-invalid-json")
    with pytest.raises(ValueError) as exc:
        prepare_environment({"GOOGLE_OAUTH_JSON_PATH": str(google)})
    assert "private-secret-invalid-json" not in str(exc.value)
    assert str(google) not in str(exc.value)


def test_AWS_자격증명을_비밀_파일로_전달할_내용으로_읽는다(tmp_path):
    credentials = tmp_path / "credentials"
    credentials.write_text(
        "[default]\n"
        "aws_access_key_id=other-id\n"
        "aws_secret_access_key=other-secret\n\n"
        "[haejwo-be-test-user]\n"
        "aws_access_key_id=test-id\n"
        "aws_secret_access_key=test-secret\n"
        "aws_session_token=test-session\n"
        "region=unused\n"
    )
    selected = read_aws_credentials(str(credentials), "haejwo-be-test-user")

    assert "[haejwo-be-test-user]" in selected
    assert "[default]" not in selected
    assert "test-id" in selected
    assert "test-secret" in selected
    assert "test-session" in selected
    assert "other-secret" not in selected
    assert "region" not in selected

    default = read_aws_credentials(str(credentials), "default")
    assert "[default]" in default
    assert "[haejwo-be-test-user]" not in default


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


def test_AWS_자격증명_오류에_파일_경로를_노출하지_않는다(tmp_path):
    path = str(tmp_path / "missing-private-file")
    with pytest.raises(ValueError) as exc:
        read_aws_credentials(path, "default")
    assert path not in str(exc.value)


def test_실제_AWS_연동_환경은_백업_서명키를_요구한다(monkeypatch, capsys):
    monkeypatch.setattr(integration_environment.sys, "argv", ["script", "up"])
    monkeypatch.setattr(
        integration_environment,
        "dotenv_values",
        lambda *a, **k: {
            "INTEGRATION_ORIGIN": "https://example.test",
            "INTEGRATION_S3_BUCKET": "test-bucket",
            "INTEGRATION_KMS_KEY_ID": "test-encryption-key",
            "INTEGRATION_AWS_CREDENTIALS_FILE": "test-credentials",
        },
    )

    assert integration_environment.main() == 2
    missing = capsys.readouterr().out
    assert "BACKUP_SIGNING_KEY_ID" in missing
    assert "BACKUP_VERIFY_KEY_IDS" in missing


def test_설정_파일이_없어도_테스트_환경을_중지한다(monkeypatch):
    monkeypatch.setattr(integration_environment.sys, "argv", ["script", "down"])
    monkeypatch.setattr(integration_environment, "dotenv_values", lambda *a, **k: {})
    monkeypatch.setattr(integration_environment, "remove_secret_files", lambda *_: None)
    monkeypatch.setattr(
        integration_environment.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=0),
    )
    assert integration_environment.main() == 0


@pytest.mark.parametrize(
    "origin",
    ["http://example.test", "https://example.test/", "https://example.test/path"],
)
def test_실제_연동_주소는_경로_없는_HTTPS여야_한다(origin):
    with pytest.raises(ValueError):
        validate_test_origin(origin)


def test_유효한_HTTPS_테스트_주소를_허용한다():
    validate_test_origin("https://example.test:8443")


def test_개발_환경은_로컬_프런트_HTTPS_주소를_허용한다():
    integration_environment.validate_development_origin("https://localhost:3000")


@pytest.mark.parametrize(
    "origin",
    [
        "http://localhost:3000",
        "https://example.test:3000",
        "https://localhost.evil.test:3000",
        "https://localhost:3000/path",
    ],
)
def test_개발_환경은_로컬이_아닌_HTTP나_경로를_차단한다(origin):
    with pytest.raises(ValueError):
        integration_environment.validate_development_origin(origin)


def test_저장소에_노출될_수_있는_인증_파일을_차단한다(tmp_path):
    with pytest.raises(ValueError):
        validate_secret_path(str(tmp_path / "credential.txt"), tmp_path)
    validate_secret_path(str(tmp_path / ".local" / "credential.txt"), tmp_path)
    validate_secret_path(str(tmp_path.parent / "credential.txt"), tmp_path)


def test_인증_파일_경로_오류를_노출하지_않는다(tmp_path, monkeypatch):
    path = tmp_path / "secret-file"
    from pathlib import Path

    def fail_resolution(*_args, **_kwargs):
        raise OSError(str(path))

    original_resolve = Path.resolve
    with monkeypatch.context() as local_patch:
        local_patch.setattr(Path, "resolve", fail_resolution)
        with pytest.raises(ValueError) as exc:
            validate_secret_path(str(path), tmp_path)
    assert Path.resolve is original_resolve
    assert str(path) not in str(exc.value)


def test_연동_비밀값은_외부에서_접근할_수_없는_디렉터리에_파일로_전달한다(tmp_path):
    directory = tmp_path / "integration-secrets"
    create_secret_files(directory, {"session_secret": "temporary-test-secret"})
    assert (directory.stat().st_mode & 0o777) == 0o700
    assert (directory / "session_secret").read_text() == "temporary-test-secret"
    assert (directory / "session_secret").stat().st_mode & 0o222 == 0


def test_비밀_디렉터리_심볼릭_링크는_차단한다(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError):
        create_secret_files(link, {"session_secret": "temporary-test-secret"})


def test_사용자가_만든_디렉터리는_덮어쓰거나_삭제하지_않는다(tmp_path):
    directory = tmp_path / "integration-secrets"
    directory.mkdir()
    existing = directory / "session_secret"
    existing.write_text("existing-data")
    with pytest.raises(ValueError):
        create_secret_files(directory, {"session_secret": "temporary-test-secret"})
    remove_secret_files(directory)
    assert existing.read_text() == "existing-data"


def test_중지할_때_생성한_비밀만_삭제하고_다른_파일은_보존한다(tmp_path):
    directory = tmp_path / "integration-secrets"
    create_secret_files(directory, {"session_secret": "temporary-test-secret"})
    other = directory / "other-file"
    other.write_text("keep")
    remove_secret_files(directory)
    assert not (directory / "session_secret").exists()
    assert other.read_text() == "keep"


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


def test_실제_연동_컨테이너는_선택한_AWS_공유_자격증명_프로필을_사용한다():
    compose = yaml.safe_load((ROOT / "compose.integration.yaml").read_text())
    environment = compose["services"]["api"]["environment"]

    assert environment["AWS_SHARED_CREDENTIALS_FILE"] == "/run/secrets/aws_credentials"
    assert environment["AWS_PROFILE"] == "${INTEGRATION_AWS_PROFILE:-default}"
    assert environment["BACKUP_SIGNING_KEY_ID"] == (
        "${BACKUP_SIGNING_KEY_ID:?Set the test backup signing key ARN}"
    )
    assert environment["BACKUP_VERIFY_KEY_IDS"] == (
        "${BACKUP_VERIFY_KEY_IDS:?Set the allowed test backup verification key IDs}"
    )


def test_채널_직접_검사는_AWS_없이_비밀값을_출력하지_않는다(monkeypatch, capsys):
    values = {
        "SLACK_BOT_TOKEN": "synthetic-slack-secret",
        "SLACK_CHANNEL_ID": "C123",
        "DISCORD_BOT_TOKEN": "synthetic-discord-secret",
        "DISCORD_DM_CHANNEL_ID": "123456789012345",
    }
    captured = {}
    monkeypatch.setattr(integration_environment.sys, "argv", ["script", "probe"])
    monkeypatch.setattr(
        integration_environment, "dotenv_values", lambda *a, **k: values
    )
    monkeypatch.setattr(
        integration_environment,
        "create_secret_files",
        lambda directory, secrets: captured.update(
            directory=directory, secrets=secrets
        ),
    )
    monkeypatch.setattr(
        integration_environment,
        "remove_secret_files",
        lambda directory: captured.update(removed=directory),
    )

    def run(command, **kwargs):
        captured["command"] = command
        captured["env"] = kwargs["env"]
        return SimpleNamespace(
            returncode=0,
            stdout="Slack 인증·대상 검사: 통과\nDiscord 인증·대상 검사: 통과\nsynthetic-slack-secret\n",
        )

    monkeypatch.setattr(integration_environment.subprocess, "run", run)
    assert integration_environment.main() == 0
    assert captured["removed"] == captured["directory"]
    assert "synthetic-slack-secret" not in capsys.readouterr().out
    assert "synthetic-slack-secret" not in captured["env"].values()
    assert any("compose.provider-probe.yaml" in arg for arg in captured["command"])
