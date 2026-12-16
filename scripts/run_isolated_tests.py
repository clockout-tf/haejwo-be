"""기존 환경과 자격증명 없이 격리된 회귀 테스트를 실행한다."""

import argparse
import os
import re
import secrets
import stat
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

PYTEST = ("python", "-m", "pytest", "-q", "-rs", "-p", "no:cacheprovider")
SEARCH_TEST = "tests/test_document_search_regression.py"
TESTMON_FILES = {
    ".testmondata",
    ".testmondata-wal",
    ".testmondata-shm",
    ".testmondata-journal",
    ".testmon-complete.json",
    "pytest-results.xml",
    "pytest-search-results.xml",
    "pytest-required-results.xml",
}
_REPORT_READ_ERRORS = (OSError, ET.ParseError, ValueError)
_TESTMON_DIRECTORY_ERRORS = (OSError, ValueError)


@dataclass(frozen=True)
class TestRunSummary:
    tests: int
    failures: int
    errors: int
    suite_errors: int

    @property
    def has_test_failure(self) -> bool:
        return self.failures > 0 or self.errors > 0


def _pytest_report_summary(report: Path) -> TestRunSummary | None:
    try:
        root = ET.parse(report).getroot()
        suites = list(root.iter("testsuite"))
        if not suites:
            return None
        tests = sum(int(suite.get("tests", "0")) for suite in suites)
        suite_errors = sum(int(suite.get("errors", "0")) for suite in suites)
        failures = sum(
            len(testcase.findall("failure")) for testcase in root.iter("testcase")
        )
        errors = sum(
            len(testcase.findall("error")) for testcase in root.iter("testcase")
        )
        return TestRunSummary(tests, failures, errors, suite_errors)
    except _REPORT_READ_ERRORS:
        return None


def _pytest_reported_test_count(report: Path) -> int | None:
    """성공한 JUnit 보고서에서 테스트 수를 반환한다."""
    summary = _pytest_report_summary(report)
    if summary is None or summary.has_test_failure:
        return None
    return summary.tests


def _testmon_directory(root: Path) -> Path:
    return root / ".testmon"


def _prepare_testmon_directory(directory: Path) -> None:
    """캐시 유형·소유자·권한을 확인하고 최소 권한으로 고정한다."""
    try:
        directory_info = directory.lstat()
    except FileNotFoundError:
        directory.mkdir(mode=0o700)
        directory_info = directory.lstat()
    if (
        stat.S_ISLNK(directory_info.st_mode)
        or not stat.S_ISDIR(directory_info.st_mode)
        or directory_info.st_uid != os.getuid()
    ):
        raise ValueError("testmon 디렉터리 유형 또는 소유자가 올바르지 않습니다.")
    directory.chmod(0o700)

    for entry in directory.iterdir():
        info = entry.lstat()
        if (
            entry.name not in TESTMON_FILES
            or stat.S_ISLNK(info.st_mode)
            or not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
        ):
            raise ValueError("testmon 캐시 파일 유형 또는 소유자가 올바르지 않습니다.")
        entry.chmod(0o600)


def _compose_command(root: Path, project: str, *, with_search: bool) -> list[str]:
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
    if with_search:
        command.extend(["-f", str(root / "compose.search-tests.yaml")])
    return command


def _run_pytest(
    compose: list[str],
    root: Path,
    env: dict[str, str],
    pytest_args: list[str],
    *,
    cache_directory: Path | None = None,
    cache_read_only: bool = False,
    capture_output: bool = False,
) -> subprocess.CompletedProcess:
    command = compose + ["run", "--build", "--rm"]
    if cache_directory is not None:
        permission = "ro" if cache_read_only else "rw"
        command.extend(
            [
                "--volume",
                f"{cache_directory}:/testmon:{permission}",
                "--env",
                "TESTMON_DATAFILE=/testmon/.testmondata",
            ]
        )
    command.extend(["tests", *pytest_args])
    return subprocess.run(
        command,
        cwd=root,
        env=env,
        check=False,
        capture_output=capture_output,
        text=capture_output,
    )


def _selected_test_count(
    compose: list[str],
    root: Path,
    env: dict[str, str],
    cache_directory: Path,
    excluded_test_paths: list[str],
) -> int | None:
    args = [*PYTEST, "--testmon", "--testmon-nocollect", "--collect-only"]
    for path in excluded_test_paths:
        args.extend(["--ignore", path])
    result = _run_pytest(
        compose,
        root,
        env,
        args,
        cache_directory=cache_directory,
        cache_read_only=True,
        capture_output=True,
    )
    output = (result.stdout or "") + (result.stderr or "")
    if output:
        print(output, end="" if output.endswith("\n") else "\n")
    if result.returncode:
        return None
    summary = re.search(r"(?m)^(\d+)(?:/\d+)?\s+tests? collected\b", output)
    if summary:
        return int(summary.group(1))
    node_ids = re.findall(r"(?m)^tests/[^\s]+::[^\s]+", output)
    return len(node_ids) if node_ids else None


def _pytest_args(
    *,
    report: str | None = None,
    testmon: bool = False,
    record_testmon: bool = False,
    test_paths: list[str] | None = None,
    exclude_test_paths: list[str] | None = None,
    ignore_search: bool = False,
) -> list[str]:
    args = list(PYTEST)
    if testmon:
        args.append("--testmon")
    elif record_testmon:
        args.append("--testmon-noselect")
    if report:
        args.append(f"--junitxml=/testmon/{report}")
    for path in exclude_test_paths or []:
        args.extend(["--ignore", path])
    if ignore_search:
        args.extend(["--ignore", SEARCH_TEST])
    args.extend(test_paths or [])
    return args


def _summary_is_complete(report: Path) -> bool:
    summary = _pytest_report_summary(report)
    return bool(
        summary
        and summary.tests > 0
        and not summary.has_test_failure
        and summary.suite_errors == 0
    )


def _safe_test_paths(root: Path, paths: list[str] | None) -> list[str]:
    result = []
    test_root = (root / "tests").resolve()
    for path in paths or []:
        resolved = (root / path).resolve()
        if (
            not resolved.is_relative_to(test_root)
            or not resolved.is_file()
            or not path.startswith("tests/")
        ):
            raise ValueError("테스트 경로는 존재하는 tests/ 파일이어야 합니다.")
        if path not in result:
            result.append(path)
    return result


def main(
    *,
    search_only: bool = False,
    test_paths: list[str] | None = None,
    testmon: bool = False,
    record_testmon: bool = False,
    exclude_test_paths: list[str] | None = None,
    required_test_paths: list[str] | None = None,
) -> int:
    if testmon and record_testmon:
        raise ValueError(
            "testmon 선택 실행과 전체 기록 실행은 함께 사용할 수 없습니다."
        )
    if search_only and (
        test_paths
        or testmon
        or record_testmon
        or exclude_test_paths
        or required_test_paths
    ):
        raise ValueError(
            "문서 검색 단독 실행에는 다른 테스트 옵션을 적용할 수 없습니다."
        )
    if test_paths and (testmon or record_testmon):
        raise ValueError("테스트 경로 실행은 testmon 선택과 분리해야 합니다.")
    if exclude_test_paths and not testmon:
        raise ValueError("영향 테스트 제외 경로는 testmon 선택에만 사용할 수 있습니다.")
    if required_test_paths and not testmon:
        raise ValueError("필수 테스트 경로는 testmon 영향 실행과 함께 사용해야 합니다.")

    root = Path(__file__).resolve().parent.parent
    selected_paths = _safe_test_paths(root, test_paths)
    excluded_paths = _safe_test_paths(root, exclude_test_paths)
    required_paths = _safe_test_paths(root, required_test_paths)
    if testmon and required_paths:
        if set(required_paths) != set(excluded_paths):
            raise ValueError("필수 테스트 경로는 영향 선택에서 모두 제외해야 합니다.")

    cache_directory = _testmon_directory(root)
    uses_cache = testmon or record_testmon
    if uses_cache:
        try:
            _prepare_testmon_directory(cache_directory)
        except _TESTMON_DIRECTORY_ERRORS:
            print("testmon 캐시를 안전하게 사용할 수 없어 전체 회귀로 전환합니다.")
            testmon = False
            record_testmon = False
            required_paths = []
            uses_cache = False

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
    with_search = search_only or testmon or SEARCH_TEST in selected_paths
    compose = _compose_command(root, project, with_search=with_search)
    status = 1
    reports = [
        cache_directory / "pytest-results.xml",
        cache_directory / "pytest-search-results.xml",
        cache_directory / "pytest-required-results.xml",
    ]
    try:
        for report in reports:
            report.unlink(missing_ok=True)

        if search_only:
            args = _pytest_args(test_paths=[SEARCH_TEST])
            status = _run_pytest(compose, root, env, args).returncode
        elif testmon:
            try:
                try:
                    selected_count = _selected_test_count(
                        compose,
                        root,
                        env,
                        cache_directory,
                        excluded_paths,
                    )
                except OSError as error:
                    raise RuntimeError(
                        "영향 테스트 선택을 실행할 수 없습니다."
                    ) from error
                if selected_count is None or selected_count == 0:
                    raise RuntimeError("영향 테스트 선택 결과를 확인할 수 없습니다.")

                selected_report = reports[0]
                args = _pytest_args(
                    report=selected_report.name,
                    testmon=True,
                    exclude_test_paths=excluded_paths,
                )
                try:
                    selected_status = _run_pytest(
                        compose,
                        root,
                        env,
                        args,
                        cache_directory=cache_directory,
                    ).returncode
                except OSError as error:
                    raise RuntimeError(
                        "영향 테스트 실행을 시작할 수 없습니다."
                    ) from error
                selected_summary = _pytest_report_summary(selected_report)
                if selected_status and (
                    selected_summary is None
                    or selected_summary.tests == 0
                    or not selected_summary.has_test_failure
                ):
                    raise RuntimeError("영향 선택 실행 오류를 확인했습니다.")
                if selected_status == 0 and (
                    selected_summary is None
                    or selected_summary.tests == 0
                    or selected_summary.suite_errors
                    or selected_summary.tests != selected_count
                ):
                    raise RuntimeError("영향 테스트 실행 결과를 확인할 수 없습니다.")
                status = selected_status
            except RuntimeError as error:
                print(f"{error} 전체 회귀로 전환합니다.")
                status = _run_full_regression(
                    compose,
                    root,
                    env,
                    cache_directory,
                    record_testmon=True,
                    reports=reports,
                )
            else:
                if required_paths:
                    args = _pytest_args(
                        report=reports[2].name,
                        record_testmon=True,
                        test_paths=required_paths,
                    )
                    required_status = _run_pytest(
                        compose,
                        root,
                        env,
                        args,
                        cache_directory=cache_directory,
                    ).returncode
                    if required_status:
                        status = required_status
                    elif status == 0 and not _summary_is_complete(reports[2]):
                        print("PR 본문 테스트 실행 결과를 확인하지 못했습니다.")
                        status = 1
        elif record_testmon:
            status = _run_full_regression(
                compose,
                root,
                env,
                cache_directory,
                record_testmon=True,
                reports=reports,
            )
        elif selected_paths:
            status = _run_pytest(
                compose,
                root,
                env,
                _pytest_args(test_paths=selected_paths),
            ).returncode
        else:
            status = _run_full_regression(
                compose,
                root,
                env,
                cache_directory,
                record_testmon=False,
                reports=reports,
            )
    except OSError:
        print("격리 테스트 프로세스를 시작할 수 없습니다.")
        status = 1
    finally:
        for report in reports:
            try:
                report.unlink(missing_ok=True)
            except OSError:
                print("testmon 임시 결과를 정리하지 못했습니다.")
                status = 1
        if uses_cache:
            try:
                _prepare_testmon_directory(cache_directory)
            except _TESTMON_DIRECTORY_ERRORS:
                print("testmon 캐시 권한을 제한하지 못했습니다.")
                status = 1
        try:
            cleanup = subprocess.run(
                compose + ["down", "--remove-orphans"],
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


def _run_full_regression(
    compose: list[str],
    root: Path,
    env: dict[str, str],
    cache_directory: Path,
    *,
    record_testmon: bool,
    reports: list[Path],
) -> int:
    split_search = not any(arg.endswith("compose.search-tests.yaml") for arg in compose)
    args = _pytest_args(
        report=reports[0].name if record_testmon else None,
        record_testmon=record_testmon,
        ignore_search=split_search,
    )
    first_status = _run_pytest(
        compose,
        root,
        env,
        args,
        cache_directory=cache_directory if record_testmon else None,
    ).returncode
    if first_status:
        return first_status
    if record_testmon and not _summary_is_complete(reports[0]):
        print("전체 회귀 실행 결과를 확인하지 못했습니다.")
        return 1
    if not split_search:
        return first_status

    print("Elasticsearch 문서 검색 회귀를 별도로 실행합니다.")
    if not any(arg.endswith("compose.search-tests.yaml") for arg in compose):
        compose.extend(["-f", str(root / "compose.search-tests.yaml")])
    search_args = _pytest_args(
        report=reports[1].name if record_testmon else None,
        record_testmon=record_testmon,
        test_paths=[SEARCH_TEST],
    )
    search_status = _run_pytest(
        compose,
        root,
        env,
        search_args,
        cache_directory=cache_directory if record_testmon else None,
    ).returncode
    if search_status == 0 and record_testmon and not _summary_is_complete(reports[1]):
        print("Elasticsearch 회귀 실행 결과를 확인하지 못했습니다.")
        return 1
    return search_status


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--search-only", action="store_true", help="문서 검색 회귀만 실행"
    )
    parser.add_argument(
        "--testmon", action="store_true", help="영향 테스트를 선택하고 안전하게 실행"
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
