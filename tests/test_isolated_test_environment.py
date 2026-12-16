"""격리 회귀 실행기의 선택·환경·정리를 검증한다."""

import sqlite3
from types import SimpleNamespace
from xml.etree import ElementTree

from scripts import run_isolated_tests, run_pr_tests


def _mock_docker(monkeypatch, calls, test_statuses):
    statuses = iter(test_statuses)

    def run(command, **kwargs):
        calls.append((command, kwargs))
        if command[1:3] == ["image", "inspect"]:
            return SimpleNamespace(returncode=1)
        if "down" in command:
            return SimpleNamespace(returncode=0)
        if "run" in command:
            return SimpleNamespace(returncode=next(statuses))
        raise AssertionError(command)

    monkeypatch.setattr(run_isolated_tests.subprocess, "run", run)


def test_전체회귀는검색을분리하고비밀환경을전달하지않는다(monkeypatch):
    calls = []
    _mock_docker(monkeypatch, calls, [0, 0])
    monkeypatch.setenv("SYNTHETIC_SECRET", "not-forwarded")

    assert run_isolated_tests.main() == 0

    test_commands = [command for command, _ in calls if "run" in command]
    assert len(test_commands) == 2
    assert "compose.search-tests.yaml" not in test_commands[0]
    assert test_commands[0][-2:] == [
        "--ignore",
        "tests/test_document_search_regression.py",
    ]
    assert any(arg.endswith("compose.search-tests.yaml") for arg in test_commands[1])
    assert test_commands[1][-1] == "tests/test_document_search_regression.py"
    assert "SYNTHETIC_SECRET" not in calls[0][1]["env"]
    cleanup = next(command for command, _ in calls if "down" in command)
    assert any(arg.endswith("compose.search-tests.yaml") for arg in cleanup)


def test_선택된테스트는필요한검색서비스만사용한다(monkeypatch):
    calls = []
    _mock_docker(monkeypatch, calls, [0, 0])

    assert (
        run_isolated_tests.main(test_paths=["tests/test_api_review_contract.py"]) == 0
    )
    assert run_isolated_tests.main(search_only=True) == 0

    test_commands = [command for command, _ in calls if "run" in command]
    assert not any(
        arg.endswith("compose.search-tests.yaml") for arg in test_commands[0]
    )
    assert test_commands[0][-1] == "tests/test_api_review_contract.py"
    assert any(arg.endswith("compose.search-tests.yaml") for arg in test_commands[1])
    assert test_commands[1][-1] == "tests/test_document_search_regression.py"


def test_전체회귀가실패해도검색은건너뛰고격리자원을정리한다(monkeypatch):
    calls = []
    _mock_docker(monkeypatch, calls, [1])

    assert run_isolated_tests.main() == 1

    test_commands = [command for command, _ in calls if "run" in command]
    assert len(test_commands) == 1
    assert any("down" in command for command, _ in calls)


def test_testmon은선택없음으로판단할때만전체기록으로재실행한다(monkeypatch, tmp_path):
    tests_root = tmp_path / "scripts"
    tests_root.mkdir()
    monkeypatch.setattr(
        run_isolated_tests, "__file__", str(tests_root / "run_isolated_tests.py")
    )
    calls = []
    _mock_docker(monkeypatch, calls, [5, 0, 0])
    counts = iter([0, 112])
    reported_count = run_isolated_tests._pytest_reported_test_count

    empty = tmp_path / "empty.xml"
    ElementTree.ElementTree(ElementTree.fromstring('<testsuite tests="0"/>')).write(
        empty
    )
    assert reported_count(empty) == 0
    failed = tmp_path / "failed.xml"
    ElementTree.ElementTree(
        ElementTree.fromstring('<testsuite tests="0" errors="1"/>')
    ).write(failed)
    assert reported_count(failed) is None
    monkeypatch.setattr(
        run_isolated_tests, "_pytest_reported_test_count", lambda _: next(counts)
    )

    assert run_isolated_tests.main(testmon=True) == 0

    test_commands = [command for command, _ in calls if "run" in command]
    assert len(test_commands) == 3
    assert "--testmon" in test_commands[0]
    assert "--testmon-noselect" in test_commands[1]
    assert test_commands[1][-2:] == [
        "--ignore",
        "tests/test_document_search_regression.py",
    ]
    assert test_commands[2][-1] == "tests/test_document_search_regression.py"


def test_testmon_캐시가_없거나_손상되면_사용하지_않는다(tmp_path):
    cache = tmp_path / ".testmondata"

    assert not run_pr_tests._testmon_cache_is_valid(cache)

    cache.write_bytes(b"corrupt sqlite")
    assert not run_pr_tests._testmon_cache_is_valid(cache)


def test_testmon_캐시가_없거나_손상되면_전체기록_실행으로_전환한다(
    monkeypatch, tmp_path
):
    calls = []
    monkeypatch.setattr(
        run_pr_tests,
        "_changed_files",
        lambda *_: [("M", "app/modules/report/service.py")],
    )
    monkeypatch.setattr(
        run_pr_tests.run_isolated_tests,
        "main",
        lambda **kwargs: calls.append(kwargs) or 0,
    )

    for case in ("missing", "corrupt"):
        root = tmp_path / case
        tests_dir = root / "tests"
        tests_dir.mkdir(parents=True)
        (tests_dir / "test_case.py").write_text(
            "def test_case(): pass\n", encoding="utf-8"
        )
        cache = root / ".testmon" / ".testmondata"
        cache.parent.mkdir()
        if case == "corrupt":
            cache.write_bytes(b"corrupt sqlite")
        output = root / "github-output"
        monkeypatch.setenv("GITHUB_OUTPUT", str(output))

        assert (
            run_pr_tests.main(
                body="## 🧪 관련 테스트\n- tests/test_case.py\n",
                base_sha="base",
                root=root,
            )
            == 0
        )
        assert calls[-1] == {"record_testmon": True}
        assert output.read_text(encoding="utf-8") == "cache_changed=false\n"
        assert not cache.exists()


def test_정상_캐시는_변경된_테스트만_영향선택에_사용한다(monkeypatch, tmp_path):
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_case.py").write_text("def test_case(): pass\n", encoding="utf-8")
    cache = tmp_path / ".testmon" / ".testmondata"
    cache.parent.mkdir()
    with sqlite3.connect(cache) as connection:
        for table, columns in run_pr_tests.TESTMON_COLUMNS.items():
            definitions = ", ".join(f'"{column}" TEXT' for column in columns)
            connection.execute(f'CREATE TABLE "{table}" ({definitions})')
        connection.execute(f"PRAGMA user_version = {run_pr_tests.TESTMON_USER_VERSION}")
    assert run_pr_tests._testmon_cache_is_valid(cache)

    calls = []
    monkeypatch.setattr(
        run_pr_tests,
        "_changed_files",
        lambda *_: [("M", "app/modules/report/service.py")],
    )
    monkeypatch.setattr(
        run_pr_tests,
        "_cache_signature",
        lambda _: "same-cache",
    )
    monkeypatch.setattr(
        run_pr_tests.run_isolated_tests,
        "main",
        lambda **kwargs: calls.append(kwargs) or 0,
    )
    output = tmp_path / "github-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))

    assert (
        run_pr_tests.main(
            body="## 🧪 관련 테스트\n- tests/test_case.py\n",
            base_sha="base",
            root=tmp_path,
        )
        == 0
    )

    assert calls == [{"test_paths": ["tests/test_case.py"], "testmon": True}]
    assert output.read_text(encoding="utf-8") == "cache_changed=false\n"


def test_삭제_이동_마이그레이션_의존성_변경은_전체회귀를_선택한다():
    risky_changes = [
        [("D", "tests/test_old.py")],
        [("R100", "tests/test_old.py"), ("R100", "tests/test_new.py")],
        [("M", "migrations/versions/0042_example.py")],
        [("M", "pyproject.toml")],
        [("M", "uv.lock")],
        [("M", ".github/workflows/ci.yml")],
        [("M", "app/bootstrap.py")],
        [("M", "app/platform/storage/s3.py")],
        [("M", "tests/fixtures/example.json")],
    ]

    assert all(run_pr_tests._needs_full_regression(change) for change in risky_changes)
    assert not run_pr_tests._needs_full_regression(
        [("M", "app/modules/report/service.py")]
    )


def test_테스트_실패시_영향_캐시를_저장하지_않는다(monkeypatch, tmp_path):
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_case.py").write_text("def test_case(): pass\n", encoding="utf-8")
    output = tmp_path / "github-output"
    cache_signature = iter(["before", "after"])
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(
        run_pr_tests, "_changed_files", lambda *_: [("M", "app/main.py")]
    )
    monkeypatch.setattr(run_pr_tests, "_testmon_cache_is_valid", lambda _: True)
    monkeypatch.setattr(
        run_pr_tests, "_cache_signature", lambda _: next(cache_signature)
    )
    monkeypatch.setattr(run_pr_tests.run_isolated_tests, "main", lambda **_: 1)

    status = run_pr_tests.main(
        body="## 🧪 관련 테스트\n- tests/test_case.py\n",
        base_sha="base",
        root=tmp_path,
    )

    assert status == 1
    assert output.read_text(encoding="utf-8") == "cache_changed=false\n"


def test_testmon_캐시의_호스트_권한과_컨테이너_사용자를_제한한다(monkeypatch, tmp_path):
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    monkeypatch.setattr(
        run_isolated_tests, "__file__", str(scripts_dir / "run_isolated_tests.py")
    )
    cache_dir = tmp_path / ".testmon"
    cache_dir.mkdir()
    cache_file = cache_dir / ".testmondata"
    cache_file.write_bytes(b"cache")
    sidecars = [cache_dir / ".testmondata-wal", cache_dir / ".testmondata-shm"]
    for sidecar in sidecars:
        sidecar.write_bytes(b"cache sidecar")
    calls = []
    _mock_docker(monkeypatch, calls, [0, 0])

    assert run_isolated_tests.main(record_testmon=True) == 0

    assert cache_dir.stat().st_mode & 0o777 == 0o700
    assert cache_file.stat().st_mode & 0o777 == 0o600
    assert all(sidecar.stat().st_mode & 0o777 == 0o600 for sidecar in sidecars)
    test_env = next(kwargs["env"] for command, kwargs in calls if "run" in command)
    assert test_env["HAEJWO_TEST_UID"] == str(run_isolated_tests.os.getuid())
    assert test_env["HAEJWO_TEST_GID"] == str(run_isolated_tests.os.getgid())
