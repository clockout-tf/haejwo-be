"""PR 본문 테스트와 전체 테스트 집합의 안전한 영향 선택을 실행한다."""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
from pathlib import Path

from scripts import run_isolated_tests

ROOT = Path(__file__).resolve().parent.parent
SECTION = "## 🧪 관련 테스트"
TESTMON_USER_VERSION = 17
TESTMON_PYTHON_VERSION = "3.14.10"
TESTMON_VERSION = "2.4.2"
TESTMON_MANIFEST = ".testmon-complete.json"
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
TESTMON_ALLOWED_FILES = {
    ".testmondata",
    ".testmondata-wal",
    ".testmondata-shm",
    ".testmondata-journal",
    TESTMON_MANIFEST,
    "pytest-results.xml",
    "pytest-search-results.xml",
    "pytest-required-results.xml",
}
_CACHE_METADATA_ERRORS = (KeyError, TypeError, ValueError)
_CACHE_DATABASE_ERRORS = (OSError, sqlite3.Error, TypeError)
_CACHE_MANIFEST_ERRORS = (OSError, UnicodeDecodeError, json.JSONDecodeError)
CACHE_ENVIRONMENT_FILES = (
    "Dockerfile",
    "compose.tests.yaml",
    "compose.search-tests.yaml",
    "pyproject.toml",
    "uv.lock",
    "scripts/run_isolated_tests.py",
    "scripts/run_pr_tests.py",
)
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
        changed.extend((fields[0], path) for path in fields[1:])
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


def _is_explanatory_docs_only(
    changed_files: list[tuple[str, str]] | None,
) -> bool:
    """설명용 Markdown만 바뀐 경우인지 확정한다."""
    if not changed_files:
        return False

    for status, path in changed_files:
        if status not in {"A", "M", "D"} and not status.startswith("R"):
            return False
        if path.startswith("/") or ".." in Path(path).parts:
            return False
        if not path.lower().endswith(".md"):
            return False
        if path in FULL_REGRESSION_FILES or path.startswith(FULL_REGRESSION_PATHS):
            return False
        if path.startswith(("app/", "tests/", "migrations/", "scripts/")):
            return False
    return True


def _has_python_change(changed_files: list[tuple[str, str]]) -> bool:
    return any(
        path.startswith(("app/", "tests/")) and path.endswith(".py")
        for _, path in changed_files
    )


def _test_files(root: Path) -> list[str]:
    paths = set((root / "tests").rglob("test_*.py"))
    paths.update((root / "tests").rglob("*_test.py"))
    return sorted(path.relative_to(root).as_posix() for path in paths)


def _cache_fingerprint(root: Path) -> str | None:
    digest = hashlib.sha256()
    try:
        for relative in CACHE_ENVIRONMENT_FILES:
            path = root / relative
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                return None
            digest.update(relative.encode())
            digest.update(path.read_bytes())
        digest.update(TESTMON_PYTHON_VERSION.encode())
        digest.update(TESTMON_VERSION.encode())
        digest.update(json.dumps(_test_files(root), separators=(",", ":")).encode())
    except OSError:
        return None
    return digest.hexdigest()


def _secure_testmon_storage(root: Path) -> bool:
    """복원된 캐시 경로를 읽기 전에 유형·소유자·접근 권한을 검사한다."""
    directory = root / ".testmon"
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
    ):
        return False

    try:
        directory.chmod(0o700)
        for entry in directory.iterdir():
            entry_info = entry.lstat()
            if (
                entry.name not in TESTMON_ALLOWED_FILES
                or stat.S_ISLNK(entry_info.st_mode)
                or not stat.S_ISREG(entry_info.st_mode)
                or entry_info.st_uid != os.getuid()
            ):
                return False
            entry.chmod(0o600)
    except OSError:
        return False
    return True


def _raw_testmon_cache_info(path: Path, root: Path) -> dict | None:
    """SQLite 구조와 영향 기록이 현재 테스트 파일 집합을 포함하는지 확인한다."""
    if not _secure_testmon_storage(root):
        return None
    if not path.exists() or path.is_symlink():
        return None
    if any(Path(f"{path}{suffix}").exists() for suffix in ("-wal", "-shm", "-journal")):
        return None

    try:
        with path.open("rb") as cache_file:
            if not cache_file.read(16).startswith(b"SQLite format 3\x00"):
                return None
        connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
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
            if (
                integrity != ("ok",)
                or version != (TESTMON_USER_VERSION,)
                or not TESTMON_TABLES.issubset(tables)
                or not all(
                    expected.issubset(columns.get(table, set()))
                    for table, expected in TESTMON_COLUMNS.items()
                )
            ):
                return None
            environments = connection.execute(
                "SELECT id, environment_name, system_packages, python_version "
                "FROM environment"
            ).fetchall()
            if (
                len(environments) != 1
                or environments[0][1] != "default"
                or not environments[0][2]
                or environments[0][3] != TESTMON_PYTHON_VERSION
            ):
                return None
            record_count = connection.execute("SELECT COUNT(*) FROM test").fetchone()[0]
            if record_count < 1:
                return None
            metadata = dict(connection.execute("SELECT dataid, data FROM metadata"))
            try:
                saved_count = int(metadata["None:tests_saved"])
                collected_count = int(metadata["None:tests_all"])
            except _CACHE_METADATA_ERRORS:
                return None
            if saved_count < record_count or collected_count < 1:
                return None
            if connection.execute(
                "SELECT COUNT(*) FROM test WHERE failed != 0 OR failed IS NULL"
            ).fetchone()[0]:
                return None
            recorded_files = {
                row[0]
                for row in connection.execute(
                    "SELECT DISTINCT file.path FROM test "
                    "JOIN file ON file.id = test.file_id"
                )
            }
            if not set(_test_files(root)).issubset(recorded_files):
                return None
            if connection.execute("SELECT COUNT(*) FROM fp").fetchone()[0] < 1:
                return None
        finally:
            connection.close()
    except _CACHE_DATABASE_ERRORS:
        return None
    return {"test_records": record_count}


def _testmon_cache_is_valid(path: Path, root: Path | None = None) -> bool:
    root = root or path.parent.parent
    info = _raw_testmon_cache_info(path, root)
    if info is None:
        return False
    manifest_path = path.parent / TESTMON_MANIFEST
    fingerprint = _cache_fingerprint(root)
    if fingerprint is None:
        return False
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except _CACHE_MANIFEST_ERRORS:
        return False
    return manifest == {
        "format": 1,
        "fingerprint": fingerprint,
        "test_records": info["test_records"],
    }


def _write_cache_manifest(root: Path) -> bool:
    cache_path = root / ".testmon" / ".testmondata"
    info = _raw_testmon_cache_info(cache_path, root)
    fingerprint = _cache_fingerprint(root)
    if info is None or fingerprint is None or not _secure_testmon_storage(root):
        return False
    manifest_path = cache_path.parent / TESTMON_MANIFEST
    try:
        with manifest_path.open("w", encoding="utf-8") as manifest_file:
            json.dump(
                {
                    "format": 1,
                    "fingerprint": fingerprint,
                    "test_records": info["test_records"],
                },
                manifest_file,
                separators=(",", ":"),
            )
        manifest_path.chmod(0o600)
        return True
    except OSError:
        return False


def _clear_testmon_cache(root: Path) -> bool:
    if not _secure_testmon_storage(root):
        return False
    directory = root / ".testmon"
    for name in (
        ".testmondata",
        ".testmondata-wal",
        ".testmondata-shm",
        ".testmondata-journal",
        TESTMON_MANIFEST,
    ):
        path = directory / name
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return False
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            return False
        path.unlink()
    return True


def _cache_signature(path: Path, root: Path | None = None) -> str | None:
    root = root or path.parent.parent
    if not _secure_testmon_storage(root):
        return None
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


def _record_full_regression(root: Path, *, cache_safe: bool) -> int:
    if not cache_safe:
        return run_isolated_tests.main()
    status = run_isolated_tests.main(record_testmon=True)
    if status == 0 and not _write_cache_manifest(root):
        print("전체 회귀 testmon 기준 캐시를 검증할 수 없습니다.")
        return 1
    return status


def record_baseline(root: Path = ROOT) -> int:
    """신뢰 브랜치의 전체 회귀를 실행하고 검증된 영향 기록을 저장한다."""
    cache_path = root / ".testmon" / ".testmondata"
    cache_safe = _secure_testmon_storage(root)
    cache_valid = cache_safe and _testmon_cache_is_valid(cache_path, root)
    if not cache_safe:
        print("testmon 기준 캐시를 안전하게 초기화할 수 없습니다.")
        return 1
    if cache_valid:
        _write_cache_output(False)
        return 0
    if not _clear_testmon_cache(root):
        print("testmon 기준 캐시를 안전하게 초기화할 수 없습니다.")
        return 1

    status = _record_full_regression(root, cache_safe=True)
    if status == 0 and not _testmon_cache_is_valid(cache_path, root):
        print("전체 회귀 testmon 기준 캐시 검증에 실패했습니다.")
        return 1
    _write_cache_output(status == 0)
    return status


def main(
    *, body: str | None = None, base_sha: str | None = None, root: Path = ROOT
) -> int:
    tests = selected_tests(
        body if body is not None else os.environ.get("PR_BODY", ""), root
    )
    base_sha = base_sha if base_sha is not None else os.environ.get("BASE_SHA")
    changed_files = _changed_files(base_sha, root)
    if _is_explanatory_docs_only(changed_files):
        print("설명 문서만 변경되어 회귀 테스트를 생략합니다.")
        _write_cache_output(False)
        return 0

    cache_path = root / ".testmon" / ".testmondata"
    cache_safe = _secure_testmon_storage(root)
    cache_valid = cache_safe and _testmon_cache_is_valid(cache_path, root)
    cache_before = _cache_signature(cache_path, root) if cache_valid else None

    if (
        not cache_valid
        or changed_files is None
        or _needs_full_regression(changed_files)
    ):
        if not cache_safe or (not cache_valid and not _clear_testmon_cache(root)):
            status = run_isolated_tests.main()
        else:
            status = _record_full_regression(root, cache_safe=True)
    elif _has_python_change(changed_files):
        status = run_isolated_tests.main(
            testmon=True,
            exclude_test_paths=tests,
            required_test_paths=tests,
        )
        if status == 0:
            _write_cache_manifest(root)
    else:
        status = run_isolated_tests.main(test_paths=tests)

    cache_after = _cache_signature(cache_path, root) if cache_safe else None
    _write_cache_output(
        status == 0
        and _testmon_cache_is_valid(cache_path, root)
        and cache_after is not None
        and cache_after != cache_before
    )
    return status


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--record-baseline",
        action="store_true",
        help="전체 회귀를 실행하고 신뢰 브랜치의 기준 캐시를 기록",
    )
    arguments = parser.parse_args()
    raise SystemExit(record_baseline() if arguments.record_baseline else main())
