"""기존 환경과 자격증명 없이 전체 회귀를 실행한다."""

import os
import secrets
import subprocess
from pathlib import Path


def main() -> int:
    root = Path(__file__).resolve().parent.parent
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
    command = [
        "docker",
        "compose",
        "--project-name",
        "haejwo-test-" + secrets.token_hex(6),
        "--env-file",
        "/dev/null",
        "-f",
        str(root / "compose.tests.yaml"),
    ]
    status = 1
    try:
        status = subprocess.run(
            command
            + [
                "up",
                "--build",
                "--abort-on-container-exit",
                "--exit-code-from",
                "tests",
            ],
            cwd=root,
            env=env,
            check=False,
        ).returncode
    except OSError:
        print("격리 테스트 Docker를 시작할 수 없습니다.")
    finally:
        try:
            cleanup = subprocess.run(
                command + ["down", "--remove-orphans", "--rmi", "local"],
                cwd=root,
                env=env,
                check=False,
            )
            if cleanup.returncode:
                print("격리 테스트 Docker 자원을 정리하지 못했습니다.")
                status = 1
        except OSError:
            print("격리 테스트 Docker 자원을 정리하지 못했습니다.")
            status = 1
    return status


if __name__ == "__main__":
    raise SystemExit(main())
