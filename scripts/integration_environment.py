"""실제 연동 테스트용 Docker 설정을 비밀값 출력 없이 준비한다."""

import json
import os
import secrets
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from configparser import ConfigParser
from configparser import Error as ConfigParserError
from io import StringIO
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values

SECRET_NAMES = (
    "google_client_id",
    "google_client_secret",
    "slack_client_id",
    "slack_client_secret",
    "session_secret",
    "aws_credentials",
    "slack_bot_token",
    "slack_target_id",
    "discord_client_id",
    "discord_client_secret",
    "discord_bot_token",
    "discord_target_id",
    "local_integration_key",
)
SECRET_MARKER = ".haejwo-integration-managed"


def local_integration_key(path: Path) -> str:
    """개발 DB의 연결 정보를 재시작 후에도 복호화할 키를 보존한다."""
    try:
        if (
            path.is_symlink()
            or path.parent.is_symlink()
            or path.parent.parent.is_symlink()
        ):
            raise ValueError
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if path.parent.stat().st_mode & 0o077:
            raise ValueError
        flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        try:
            fd = os.open(path, flags, 0o600)
        except FileExistsError:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        else:
            with os.fdopen(fd, "w", encoding="utf-8") as created:
                created.write(secrets.token_urlsafe(48))
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd, encoding="utf-8") as saved:
            if os.fstat(saved.fileno()).st_mode & 0o077:
                raise ValueError
            value = saved.read()
        if len(value) < 32:
            raise ValueError
        return value
    except OSError, UnicodeError, ValueError:
        raise ValueError("개발 연동 암호화 키 파일을 확인하세요.") from None


def development_tls_files(directory: Path) -> tuple[str, str]:
    """로컬 HTTPS 인증서와 키를 생성하고 이후 실행에서 재사용한다."""
    try:
        if directory.is_symlink() or directory.parent.is_symlink():
            raise ValueError
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if directory.stat().st_mode & 0o077:
            raise ValueError
        cert, key = directory / "certificate.pem", directory / "key.pem"
        if cert.is_symlink() or key.is_symlink():
            raise ValueError
        if not cert.exists() and not key.exists():
            result = subprocess.run(
                [
                    "openssl",
                    "req",
                    "-x509",
                    "-newkey",
                    "rsa:2048",
                    "-sha256",
                    "-nodes",
                    "-days",
                    "365",
                    "-subj",
                    "/CN=localhost",
                    "-addext",
                    "subjectAltName=DNS:localhost",
                    "-keyout",
                    str(key),
                    "-out",
                    str(cert),
                ],
                capture_output=True,
                check=False,
            )
            if result.returncode:
                raise ValueError
            key.chmod(0o600)
            cert.chmod(0o600)
        if not cert.is_file() or not key.is_file() or key.stat().st_mode & 0o077:
            raise ValueError
        return cert.read_text(), key.read_text()
    except OSError, UnicodeError, ValueError:
        raise ValueError("개발 HTTPS 인증서 파일을 확인하세요.") from None


def prepare_environment(values: Mapping[str, str | None]) -> dict[str, str]:
    """Google 웹 OAuth 파일과 Slack 설정을 Compose 비밀 입력으로 변환한다."""
    try:
        path = values.get("GOOGLE_OAUTH_JSON_PATH")
        if not path:
            raise ValueError
        web = json.loads(Path(path).expanduser().read_text(encoding="utf-8"))["web"]
        client_id, client_secret = web["client_id"], web["client_secret"]
        if not all(
            isinstance(v, str) and v.strip() for v in (client_id, client_secret)
        ):
            raise ValueError
    except OSError, ValueError, TypeError, KeyError:
        raise ValueError("Google 웹 OAuth JSON 설정을 확인하세요.") from None
    return {
        "INTEGRATION_GOOGLE_CLIENT_ID": client_id,
        "INTEGRATION_GOOGLE_CLIENT_SECRET": client_secret,
        "INTEGRATION_SLACK_CLIENT_ID": values.get("SLACK_CLIENT_ID") or "",
        "INTEGRATION_SLACK_CLIENT_SECRET": values.get("SLACK_CLIENT_SECRET") or "",
    }


def discord_secrets(values: Mapping[str, str | None]) -> dict[str, str]:
    return {
        name: values.get(name.upper()) or ""
        for name in ("discord_client_id", "discord_client_secret", "discord_bot_token")
    }


def read_aws_credentials(path: str, profile: str) -> str:
    """선택된 정적 AWS 자격증명만 전달하고 입력 오류의 경로를 감춘다."""
    try:
        parser = ConfigParser(interpolation=None)
        parser.read_string(Path(path).expanduser().read_text(encoding="utf-8"))
        if (
            not isinstance(profile, str)
            or not profile.strip()
            or parser.defaults()
            or not parser.has_section(profile)
        ):
            raise ValueError

        supported_keys = (
            "aws_access_key_id",
            "aws_secret_access_key",
            "aws_session_token",
            "aws_security_token",
        )
        values = {
            key: parser.get(profile, key, raw=True)
            for key in supported_keys
            if parser.has_option(profile, key)
        }
        if any(
            not values.get(key, "").strip()
            for key in ("aws_access_key_id", "aws_secret_access_key")
        ):
            raise ValueError

        selected = ConfigParser(interpolation=None)
        selected.add_section(profile)
        selected[profile].update(values)
        output = StringIO()
        selected.write(output)
        return output.getvalue()
    except OSError, UnicodeError, ConfigParserError, ValueError:
        raise ValueError("테스트용 AWS 프로필 자격증명 파일을 확인하세요.") from None


def validate_test_origin(origin: str) -> None:
    """보안 쿠키와 OAuth에 사용할 경로 없는 HTTPS 주소를 확인한다."""
    try:
        parsed = urlsplit(origin)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.path
            or parsed.query
            or parsed.fragment
            or parsed.port == 0
        ):
            raise ValueError
    except ValueError:
        raise ValueError("테스트 HTTPS 서비스 주소를 확인하세요.") from None


def validate_development_origin(origin: str) -> None:
    """개발 Compose가 실제로 여는 동일 출처만 허용한다."""
    if origin != "https://localhost:3000":
        raise ValueError("로컬 개발 서비스 주소는 https://localhost:3000이어야 합니다.")


def validate_secret_path(path: str, root: Path) -> None:
    """빌드 컨텍스트와 저장소에 포함될 수 있는 인증 파일을 차단한다."""
    try:
        resolved_root = root.resolve()
        secret_path = Path(path).expanduser()
        resolved = secret_path.resolve()
    except OSError, RuntimeError:
        raise ValueError("인증 파일 경로를 확인하세요.") from None
    if not secret_path.is_absolute():
        raise ValueError("인증 파일은 절대 경로로 지정하세요.")
    if resolved.is_relative_to(resolved_root) and not resolved.is_relative_to(
        resolved_root / ".local"
    ):
        raise ValueError("인증 파일은 저장소 밖이나 .local 디렉터리에 두세요.")


def create_secret_files(directory: Path, values: Mapping[str, str]) -> None:
    """사용자 전용 디렉터리에 컨테이너가 읽을 비밀 파일을 준비한다."""
    if directory.is_symlink() or directory.parent.is_symlink():
        raise ValueError("테스트 비밀 파일 디렉터리를 확인하세요.")
    if any(name not in SECRET_NAMES for name in values):
        raise ValueError("테스트 비밀 파일 이름을 확인하세요.")
    try:
        marker = directory / SECRET_MARKER
        if directory.exists():
            if marker.is_symlink() or not marker.is_file():
                raise ValueError("기존 테스트 비밀 디렉터리를 확인하세요.")
        else:
            directory.mkdir(mode=0o700, parents=True)
            marker.touch(mode=0o600, exist_ok=False)
        directory.chmod(0o700)
        for name, value in values.items():
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=directory, delete=False
            ) as temp:
                temporary = Path(temp.name)
                try:
                    temp.write(value)
                    temp.flush()
                    temporary.chmod(0o444)
                    temporary.replace(directory / name)
                except OSError:
                    temporary.unlink(missing_ok=True)
                    raise
    except OSError:
        raise ValueError("테스트 비밀 파일을 준비할 수 없습니다.") from None


def remove_secret_files(directory: Path) -> None:
    """이 도구가 사용하는 비밀 파일만 제거한다."""
    if (
        directory.is_symlink()
        or directory.parent.is_symlink()
        or not directory.exists()
    ):
        return
    marker = directory / SECRET_MARKER
    if marker.is_symlink() or not marker.is_file():
        return
    for name in SECRET_NAMES:
        (directory / name).unlink(missing_ok=True)
    marker.unlink()
    try:
        directory.rmdir()
    except OSError:
        pass


def probe_channels(root: Path) -> int:
    """AWS 없이 외부 채널의 인증과 수신 대상만 확인한다."""
    values = dotenv_values(root / ".env", interpolate=False)
    try:
        validate_secret_path(values.get("GOOGLE_OAUTH_JSON_PATH") or "", root)
        prepare_environment(values)
        print("Google OAuth 파일 형식: 확인 (실제 로그인은 미검증)")
    except ValueError:
        print("Google OAuth 파일 형식: 미확인 (실제 로그인은 미검증)")
    names = {
        "slack_bot_token": "SLACK_BOT_TOKEN",
        "slack_target_id": "SLACK_CHANNEL_ID",
        "discord_bot_token": "DISCORD_BOT_TOKEN",
        "discord_target_id": "DISCORD_DM_CHANNEL_ID",
    }
    missing = [name for name in names.values() if not values.get(name)]
    if missing:
        print("채널 확인에 필요한 설정이 비어 있습니다: " + ", ".join(missing))
        return 2
    directory = root / ".local" / "provider-probe-secrets"
    if directory.exists() or directory.is_symlink():
        print("이전 채널 확인의 비밀 파일 정리가 필요합니다.")
        return 2
    try:
        create_secret_files(
            directory, {key: values[name] or "" for key, name in names.items()}
        )
    except ValueError as error:
        try:
            remove_secret_files(directory)
        except OSError:
            print("채널 검사 비밀 파일을 정리하지 못했습니다.")
        print(str(error))
        return 2
    allowed = (
        "PATH",
        "HOME",
        "USER",
        "TMPDIR",
        "DOCKER_HOST",
        "DOCKER_CONTEXT",
        "DOCKER_CONFIG",
    )
    env = {key: os.environ[key] for key in allowed if key in os.environ}
    env["INTEGRATION_SECRETS_DIR"] = str(directory)
    command = [
        "docker",
        "compose",
        "--project-name",
        "haejwo-provider-probe-" + secrets.token_hex(6),
        "--env-file",
        "/dev/null",
        "-f",
        str(root / "compose.provider-probe.yaml"),
    ]
    status = 1
    try:
        result = subprocess.run(
            command + ["run", "--rm", "--build", "--no-deps", "probe"],
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        permitted = {
            f"{provider} 인증·대상 검사: {state}"
            for provider in ("Slack", "Discord")
            for state in ("통과", "실패")
        }
        for line in result.stdout.splitlines():
            if line in permitted:
                print(line)
        if result.returncode:
            print("채널 검사를 완료하지 못했습니다. 설정과 네트워크를 확인하세요.")
        status = result.returncode
    except OSError:
        print("채널 검사 컨테이너를 실행할 수 없습니다.")
    finally:
        try:
            cleanup = subprocess.run(
                command + ["down"], cwd=root, env=env, capture_output=True, check=False
            )
            if cleanup.returncode:
                print("채널 검사 Docker 자원을 정리하지 못했습니다.")
                status = 1
        except OSError:
            print("채널 검사 Docker 자원을 정리하지 못했습니다.")
            status = 1
        try:
            remove_secret_files(directory)
        except OSError:
            print("채널 검사 비밀 파일을 정리하지 못했습니다.")
            status = 1
    return status


def development_environment(root: Path, start: bool) -> int:
    """AWS 없이 로컬 저장소와 실제 연동 어댑터를 사용하는 환경을 관리한다."""
    directory = root / ".local" / "development-secrets"
    env = {
        key: os.environ[key]
        for key in (
            "PATH",
            "HOME",
            "USER",
            "TMPDIR",
            "DOCKER_HOST",
            "DOCKER_CONTEXT",
            "DOCKER_CONFIG",
        )
        if key in os.environ
    }
    env["INTEGRATION_SECRETS_DIR"] = str(directory)
    env["INTEGRATION_TLS_DIR"] = str(root / ".local" / "development-tls")
    env["INTEGRATION_ORIGIN"] = "https://unused.invalid"
    if start:
        values = dotenv_values(root / ".env", interpolate=False)
        try:
            origin = values.get("INTEGRATION_ORIGIN") or ""
            validate_development_origin(origin)
            validate_secret_path(values.get("GOOGLE_OAUTH_JSON_PATH") or "", root)
            prepared = prepare_environment(values)
            key = local_integration_key(root / ".local" / "development-key" / "key")
            development_tls_files(root / ".local" / "development-tls")
            create_secret_files(
                directory,
                {
                    "google_client_id": prepared["INTEGRATION_GOOGLE_CLIENT_ID"],
                    "google_client_secret": prepared[
                        "INTEGRATION_GOOGLE_CLIENT_SECRET"
                    ],
                    "slack_client_id": prepared["INTEGRATION_SLACK_CLIENT_ID"],
                    "slack_client_secret": prepared["INTEGRATION_SLACK_CLIENT_SECRET"],
                    **discord_secrets(values),
                    "session_secret": secrets.token_urlsafe(48),
                    "local_integration_key": key,
                },
            )
            env["INTEGRATION_ORIGIN"] = origin
        except ValueError as error:
            print(str(error))
            return 2
    command = [
        "docker",
        "compose",
        "--project-name",
        "haejwo-development",
        "--env-file",
        "/dev/null",
        "-f",
        str(root / "compose.development.yaml"),
        "up" if start else "down",
    ]
    if start:
        command += ["--build", "--detach", "--force-recreate"]
    try:
        result = subprocess.run(
            command, cwd=root, env=env, capture_output=True, check=False
        )
        if result.returncode:
            print(
                "개발 Docker 환경 실행에 실패했습니다. 설정과 Docker 상태를 확인하세요."
            )
            return result.returncode
        if not start:
            remove_secret_files(directory)
    except OSError:
        print("개발 Docker 환경을 실행하거나 비밀 파일을 정리할 수 없습니다.")
        return 1
    print(
        "개발 연동 환경을 시작했습니다." if start else "개발 연동 환경을 중지했습니다."
    )
    return 0


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in {
        "up",
        "down",
        "probe",
        "local-up",
        "local-down",
    }:
        print(
            "사용법: uv run python scripts/integration_environment.py up|down|probe|local-up|local-down"
        )
        return 2
    if sys.argv[1] in {"local-up", "local-down"}:
        return development_environment(
            Path(__file__).resolve().parent.parent, sys.argv[1] == "local-up"
        )
    if sys.argv[1] == "probe":
        return probe_channels(Path(__file__).resolve().parent.parent)
    start = sys.argv[1] == "up"
    root = Path(__file__).resolve().parent.parent
    secret_dir = root / ".local" / "integration-secrets"
    names = (
        "INTEGRATION_ORIGIN",
        "INTEGRATION_S3_BUCKET",
        "INTEGRATION_KMS_KEY_ID",
        "BACKUP_SIGNING_KEY_ID",
        "BACKUP_VERIFY_KEY_IDS",
        "INTEGRATION_AWS_CREDENTIALS_FILE",
    )
    if start:
        values = dotenv_values(root / ".env", interpolate=False)
        missing = [name for name in names if not values.get(name)]
        if missing:
            print("테스트 환경에 필요한 설정이 비어 있습니다: " + ", ".join(missing))
            return 2
        try:
            profile = values.get("INTEGRATION_AWS_PROFILE") or "default"
            validate_test_origin(values["INTEGRATION_ORIGIN"] or "")
            validate_secret_path(values.get("GOOGLE_OAUTH_JSON_PATH") or "", root)
            validate_secret_path(values["INTEGRATION_AWS_CREDENTIALS_FILE"] or "", root)
            prepared = prepare_environment(values)
            secret_values = {
                "google_client_id": prepared["INTEGRATION_GOOGLE_CLIENT_ID"],
                "google_client_secret": prepared["INTEGRATION_GOOGLE_CLIENT_SECRET"],
                "slack_client_id": prepared["INTEGRATION_SLACK_CLIENT_ID"],
                "slack_client_secret": prepared["INTEGRATION_SLACK_CLIENT_SECRET"],
                **discord_secrets(values),
                "session_secret": secrets.token_urlsafe(48),
                "aws_credentials": read_aws_credentials(
                    values["INTEGRATION_AWS_CREDENTIALS_FILE"] or "", profile
                ),
            }
            create_secret_files(secret_dir, secret_values)
        except ValueError as error:
            print(str(error))
            return 2
        env = {name: values[name] or "" for name in names[:-1]}
        if values.get("INTEGRATION_AWS_REGION"):
            env["INTEGRATION_AWS_REGION"] = values["INTEGRATION_AWS_REGION"] or ""
        env["INTEGRATION_AWS_PROFILE"] = profile
    else:
        # 중지는 인증 파일의 존재나 유효성에 의존하지 않는다.
        env = {name: "unused" for name in names[:-1]}
    allowed = (
        "PATH",
        "HOME",
        "USER",
        "TMPDIR",
        "DOCKER_HOST",
        "DOCKER_CONTEXT",
        "DOCKER_CONFIG",
    )
    env.update({key: os.environ[key] for key in allowed if key in os.environ})
    env["INTEGRATION_SECRETS_DIR"] = str(secret_dir)
    command = [
        "docker",
        "compose",
        "--project-name",
        "haejwo-integration",
        "--env-file",
        "/dev/null",
        "-f",
        str(root / "compose.integration.yaml"),
        "up" if start else "down",
    ]
    if start:
        command += ["--build", "--detach", "--force-recreate"]
    try:
        result = subprocess.run(
            command, cwd=root, env=env, capture_output=True, check=False
        )
    except OSError:
        print("Docker Compose를 실행할 수 없습니다.")
        return 1
    if result.returncode:
        print("Docker Compose 실행에 실패했습니다. 설정과 Docker 상태를 확인하세요.")
        return result.returncode
    if not start:
        try:
            remove_secret_files(secret_dir)
        except OSError:
            print("테스트 환경은 중지했지만 비밀 파일을 정리하지 못했습니다.")
            return 1
    print(
        "실제 연동 테스트 환경을 시작했습니다."
        if start
        else "실제 연동 테스트 환경을 중지했습니다."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
