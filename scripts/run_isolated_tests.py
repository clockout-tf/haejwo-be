"""기존 환경과 자격증명 없이 격리된 회귀 테스트를 실행한다."""

import argparse
import os
import secrets
import subprocess
from pathlib import Path


def main(*, search_only: bool = False, test_paths: list[str] | None = None) -> int:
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
    project = "haejwo-test-" + secrets.token_hex(6)
    command = [
        "docker",
        "compose",
        "--project-name",
        project,
        "--env-file",
        "/dev/null",
        "-f",
        str(root / "compose.tests.yaml"),
    ]
    if not test_paths or "tests/document_search_regression.py" in test_paths:
        command += ["-f", str(root / "compose.search-tests.yaml")]
    test_args = [
        "up",
        "--build",
        "--abort-on-container-exit",
        "--exit-code-from",
        "tests",
    ]
    if search_only:
        test_args = [
            "run",
            "--build",
            "--rm",
            "tests",
            "python",
            "-m",
            "pytest",
            "-q",
            "-rs",
            "-p",
            "no:cacheprovider",
            "tests/document_search_regression.py",
        ]
    elif test_paths:
        test_args = [
            "run",
            "--build",
            "--rm",
            "tests",
            "python",
            "-m",
            "pytest",
            "-q",
            "-rs",
            "-p",
            "no:cacheprovider",
            *test_paths,
        ]
    status = 1
    try:
        status = subprocess.run(
            command + test_args,
            cwd=root,
            env=env,
            check=False,
        ).returncode
    except OSError:
        print("격리 테스트 Docker를 시작할 수 없습니다.")
    finally:
        try:
            cleanup = subprocess.run(
                command + ["down", "--remove-orphans"],
                cwd=root,
                env=env,
                check=False,
            )
            if cleanup.returncode:
                print("격리 테스트 Docker 자원을 정리하지 못했습니다.")
                status = 1
            for service in ("tests", "elasticsearch"):
                image = f"{project}-{service}:latest"
                found = subprocess.run(
                    ["docker", "image", "inspect", image],
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
                if found.returncode == 0:
                    removed = subprocess.run(
                        ["docker", "image", "rm", image],
                        env=env,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                    )
                    if removed.returncode:
                        print("격리 테스트 이미지 태그를 정리하지 못했습니다.")
                        status = 1
        except OSError:
            print("격리 테스트 Docker 자원을 정리하지 못했습니다.")
            status = 1
    return status


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--search-only", action="store_true", help="문서 검색 회귀만 실행"
    )
    raise SystemExit(main(search_only=parser.parse_args().search_only))
