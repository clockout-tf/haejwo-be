"""PR에 적힌 테스트를 확인하고 안전한 영향 테스트만 실행한다."""

import hashlib
import os
import re
import sqlite3
import subprocess
from pathlib import Path

from scripts import run_isolated_tests

ROOT = Path(__file__).resolve().parent.parent
SECTION = "## 🧪 관련 테스트"
TESTMON_USER_VERSION = 17
TESTMON_TABLES = {"environment", "file", "fp", "metadata", "test"}
TESTMON_COLUMNS = {
    "environment": {"id", "environment_name", "system_packages", "python_version"},
    "file": {"id", "environment_id", "path", "fsha"},
    "fp": {"id", "file_id", "checksums", "stale"},
    "metadata": {"dataid", "data"},
    "test": {
        "environment_id",
        "file_id",
        "name",
        "duration",
        "failed",
        "forced",
        "deps",
    },
}
FULL_REGRESSION_PATHS = (
    ".github/workflows/",
    "app/platform/",
    "docs/approved_report_templates/",
    "migrations/",
    "tests/fixtures/",
)
FULL_REGRESSION_FILES = {
    "Dockerfile",
    "app/bootstrap.py",
    "app/core/config.py",
    "app/core/dependencies.py",
    "compose.integration.yaml",
    "compose.production.yaml",
    "compose.search-tests.yaml",
    "compose.tests.yaml",
    "pyproject.toml",
    "uv.lock",
    "scripts/run_isolated_tests.py",
    "scripts/run_pr_tests.py",
    "tests/conftest.py",
}


def selected_tests(body: str, root: Path = ROOT) -> list[str]:
    """관련 테스트 목차의 목록을 검증해 안전한 파일 경로만 반환한다."""
    lines = body.splitlines()
    try:
        start = lines.index(SECTION) + 1
    except ValueError as error:
        raise ValueError("PR 본문에 관련 테스트 목차가 필요합니다.") from error

    paths = []
    for line in lines[start:]:
        if line.startswith("## "):
            break
        if not line.strip() or line.strip() == "---":
            continue
        match = re.fullmatch(
            r"\s*-\s+(?:`(tests/[a-zA-Z0-9_/-]+\.py)`|(tests/[a-zA-Z0-9_/-]+\.py))\s*",
            line,
        )
        if not match:
            raise ValueError("관련 테스트에는 테스트 파일 경로만 적어주세요.")
        path = match.group(1) or match.group(2)
        resolved = (root / path).resolve()
        if (
            not resolved.is_relative_to((root / "tests").resolve())
            or not resolved.is_file()
        ):
            raise ValueError(f"테스트 파일을 찾을 수 없습니다: {path}")
        if path not in paths:
            paths.append(path)
    if not paths:
        raise ValueError("관련 테스트 목차에 실행할 테스트 파일을 적어주세요.")
    return paths


def _changed_files(base_sha: str | None, root: Path) -> list[tuple[str, str]] | None:
    """base diff를 상태와 경로로 반환하고, 확정할 수 없으면 None을 반환한다."""
    if not base_sha:
        return None
    result = subprocess.run(
        [
            "git",
            "diff",
            "--name-status",
            "--find-renames",
            f"{base_sha}...HEAD",
        ],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        return None

    changed = []
    for line in result.stdout.splitlines():
        fields = line.split("\t")
        if len(fields) < 2:
            return None
        status = fields[0]
        changed.extend((status, path) for path in fields[1:])
    return changed


def _needs_full_regression(changed_files: list[tuple[str, str]]) -> bool:
    if not changed_files:
        return True
    for status, path in changed_files:
        if status != "M":
            return True
        if path in FULL_REGRESSION_FILES or path.startswith(FULL_REGRESSION_PATHS):
            return True
        if path.startswith(("app/", "tests/")) and path.endswith(".py"):
            continue
        if path.startswith("docs/") and path.endswith(".md"):
            continue
        return True
    return False


def _has_python_change(changed_files: list[tuple[str, str]]) -> bool:
    return any(
        path.startswith(("app/", "tests/")) and path.endswith(".py")
        for _, path in changed_files
    )


def _testmon_cache_is_valid(path: Path) -> bool:
    if not path.is_file() or path.is_symlink():
        return False
    try:
        connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        try:
            integrity = connection.execute("PRAGMA quick_check").fetchone()
            version = connection.execute("PRAGMA user_version").fetchone()
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            columns = {
                table: {
                    row[1]
                    for row in connection.execute(f'PRAGMA table_info("{table}")')
                }
                for table in TESTMON_TABLES
                if table in tables
            }
        finally:
            connection.close()
    except sqlite3.Error:
        return False
    return (
        integrity == ("ok",)
        and version == (TESTMON_USER_VERSION,)
        and TESTMON_TABLES.issubset(tables)
        and all(
            required_columns.issubset(columns.get(table, set()))
            for table, required_columns in TESTMON_COLUMNS.items()
        )
    )


def _cache_signature(path: Path) -> str | None:
    try:
        digest = hashlib.sha256()
        with path.open("rb") as cache_file:
            for chunk in iter(lambda: cache_file.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _write_cache_output(changed: bool) -> None:
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with Path(output).open("a", encoding="utf-8") as output_file:
            output_file.write(f"cache_changed={'true' if changed else 'false'}\n")


def main(
    *, body: str | None = None, base_sha: str | None = None, root: Path = ROOT
) -> int:
    tests = selected_tests(
        body if body is not None else os.environ.get("PR_BODY", ""), root
    )
    base_sha = base_sha if base_sha is not None else os.environ.get("BASE_SHA")
    changed_files = _changed_files(base_sha, root)
    cache_path = root / ".testmon" / ".testmondata"
    cache_valid = _testmon_cache_is_valid(cache_path)
    cache_before = _cache_signature(cache_path)

    if (
        not cache_valid
        or changed_files is None
        or _needs_full_regression(changed_files)
    ):
        if not cache_valid:
            for invalid_path in (
                cache_path,
                Path(f"{cache_path}-wal"),
                Path(f"{cache_path}-shm"),
            ):
                if invalid_path.is_symlink() or invalid_path.is_file():
                    invalid_path.unlink(missing_ok=True)
        status = run_isolated_tests.main(record_testmon=True)
    elif _has_python_change(changed_files):
        status = run_isolated_tests.main(test_paths=tests, testmon=True)
    else:
        status = run_isolated_tests.main(test_paths=tests)

    cache_after = _cache_signature(cache_path)
    _write_cache_output(
        status == 0 and cache_after is not None and cache_after != cache_before
    )
    return status


if __name__ == "__main__":
    raise SystemExit(main())
