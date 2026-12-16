"""기존 환경과 자격증명 없이 격리된 회귀 테스트를 실행한다."""

import argparse
import os
import secrets
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path


def _pytest_reported_test_count(report: Path) -> int | None:
    try:
        root = ET.parse(report).getroot()
        suites = root.iter("testsuite")
        count = 0
        for suite in suites:
            if int(suite.get("errors", "0")) or int(suite.get("failures", "0")):
                return None
            count += int(suite.get("tests", "0"))
        return count
    except OSError:
        return None
    except ET.ParseError:
        return None
    except ValueError:
        return None


def main(
    *,
    search_only: bool = False,
    test_paths: list[str] | None = None,
    testmon: bool = False,
    record_testmon: bool = False,
) -> int:
    if testmon and record_testmon:
        raise ValueError(
            "testmon 선택 실행과 전체 기록 실행은 함께 사용할 수 없습니다."
        )
    if search_only and (test_paths or testmon or record_testmon):
        raise ValueError(
            "문서 검색 단독 실행에는 다른 테스트 옵션을 적용할 수 없습니다."
        )
    if test_paths and record_testmon:
        raise ValueError("전체 기록 실행에는 개별 테스트 경로를 지정할 수 없습니다.")

    root = Path(__file__).resolve().parent.parent
    testmon_dir = root / ".testmon"
    testmon_data = testmon_dir / ".testmondata"
    testmon_files = (
        testmon_data,
        Path(f"{testmon_data}-wal"),
        Path(f"{testmon_data}-shm"),
    )
    testmon_report = testmon_dir / "pytest-results.xml"
    if testmon or record_testmon:
        testmon_dir.mkdir(mode=0o700, exist_ok=True)
        if testmon_dir.is_symlink():
            raise ValueError("testmon 디렉터리는 심볼릭 링크일 수 없습니다.")
        testmon_dir.chmod(0o700)
        for cache_file in testmon_files:
            if cache_file.is_symlink():
                raise ValueError("testmon 데이터는 심볼릭 링크일 수 없습니다.")
            if cache_file.exists():
                cache_file.chmod(0o600)
    if testmon:
        testmon_report.unlink(missing_ok=True)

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
    if hasattr(os, "getuid") and hasattr(os, "getgid"):
        env["HAEJWO_TEST_UID"] = str(os.getuid())
        env["HAEJWO_TEST_GID"] = str(os.getgid())

    project = "haejwo-test-" + secrets.token_hex(6)
    search_test = "tests/test_document_search_regression.py"
    compose_search = str(root / "compose.search-tests.yaml")
    base_command = [
        "docker",
        "compose",
        "--project-name",
        project,
        "--env-file",
        "/dev/null",
        "-f",
        str(root / "compose.tests.yaml"),
    ]
    command = base_command.copy()
    split_search = not search_only and not test_paths
    if search_only or (test_paths and search_test in test_paths):
        command.extend(["-f", compose_search])

    pytest_args = ["python", "-m", "pytest", "-q", "-rs", "-p", "no:cacheprovider"]
    if search_only:
        pytest_args.append(search_test)
    elif testmon:
        pytest_args.extend(["--testmon", "--junitxml=/testmon/pytest-results.xml"])
        if test_paths:
            pytest_args.extend(test_paths)
    elif record_testmon:
        pytest_args.append("--testmon-noselect")
    elif test_paths:
        pytest_args.extend(test_paths)
    if split_search:
        pytest_args.extend(["--ignore", search_test])

    status = 1
    try:
        status = subprocess.run(
            command + ["run", "--build", "--rm", "tests", *pytest_args],
            cwd=root,
            env=env,
            check=False,
        ).returncode
        if testmon:
            selected_count = _pytest_reported_test_count(testmon_report)
            if selected_count == 0 or (selected_count is None and status == 0):
                print("영향 테스트를 확인할 수 없어 전체 회귀를 실행합니다.")
                fallback_args = [
                    "python",
                    "-m",
                    "pytest",
                    "-q",
                    "-rs",
                    "-p",
                    "no:cacheprovider",
                    "--testmon-noselect",
                    "--junitxml=/testmon/pytest-results.xml",
                    "--ignore",
                    search_test,
                ]
                command = base_command.copy()
                status = subprocess.run(
                    command + ["run", "--build", "--rm", "tests", *fallback_args],
                    cwd=root,
                    env=env,
                    check=False,
                ).returncode
                fallback_count = _pytest_reported_test_count(testmon_report)
                if status == 0 and (fallback_count is None or fallback_count == 0):
                    print("전체 회귀 테스트 실행 결과를 확인하지 못했습니다.")
                    status = 1
                split_search = True
                record_testmon = True

        if status == 0 and split_search:
            print("Elasticsearch 문서 검색 회귀를 별도로 실행합니다.")
            command.extend(["-f", compose_search])
            search_args = [
                "python",
                "-m",
                "pytest",
                "-q",
                "-rs",
                "-p",
                "no:cacheprovider",
            ]
            if record_testmon:
                search_args.append("--testmon-noselect")
            search_args.append(search_test)
            status = subprocess.run(
                command + ["run", "--build", "--rm", "tests", *search_args],
                cwd=root,
                env=env,
                check=False,
            ).returncode
    except OSError:
        print("격리 테스트 Docker를 시작할 수 없습니다.")
    finally:
        if testmon:
            testmon_report.unlink(missing_ok=True)
        if testmon or record_testmon:
            try:
                for cache_file in testmon_files:
                    if cache_file.is_file() and not cache_file.is_symlink():
                        cache_file.chmod(0o600)
                if testmon_dir.is_dir() and not testmon_dir.is_symlink():
                    testmon_dir.chmod(0o700)
            except OSError:
                print("testmon 캐시 접근 권한을 제한하지 못했습니다.")
                status = 1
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
    parser.add_argument(
        "--testmon", action="store_true", help="변경된 코드에 영향받은 테스트만 실행"
    )
    parser.add_argument(
        "--record-testmon", action="store_true", help="전체 실행하며 테스트 영향 기록"
    )
    arguments = parser.parse_args()
    try:
        status = main(
            search_only=arguments.search_only,
            testmon=arguments.testmon,
            record_testmon=arguments.record_testmon,
        )
    except ValueError as error:
        parser.error(str(error))
    raise SystemExit(status)
