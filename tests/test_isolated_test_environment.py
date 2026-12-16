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
            result = next(statuses)
            if isinstance(result, int):
                return SimpleNamespace(returncode=result, stdout="", stderr="")
            return result
        raise AssertionError(command)

    monkeypatch.setattr(run_isolated_tests.subprocess, "run", run)


def _write_cache_fixture(root, *, python_version="3.14.10", include_records=True):
    tests_dir = root / "tests"
    tests_dir.mkdir(exist_ok=True)
    if not list(tests_dir.glob("test_*.py")):
        (tests_dir / "test_case.py").write_text(
            "def test_case(): pass\n", encoding="utf-8"
        )
    for relative in run_pr_tests.CACHE_ENVIRONMENT_FILES:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_text(relative, encoding="utf-8")

    cache = root / ".testmon" / ".testmondata"
    cache.parent.mkdir(mode=0o700, exist_ok=True)
    with sqlite3.connect(cache) as connection:
        connection.executescript(
            "CREATE TABLE environment (id INTEGER, environment_name TEXT, "
            "system_packages TEXT, python_version TEXT);"
            "CREATE TABLE file (id INTEGER, environment_id INTEGER, path TEXT, fsha TEXT);"
            "CREATE TABLE fp (id INTEGER, file_id INTEGER, checksums BLOB, stale INTEGER);"
            "CREATE TABLE metadata (dataid TEXT, data TEXT);"
            "CREATE TABLE test (environment_id INTEGER, file_id INTEGER, name TEXT, "
            "duration REAL, failed INTEGER, forced INTEGER, deps BLOB);"
        )
        connection.execute(
            "INSERT INTO environment VALUES (1, 'default', 'pytest-testmon 2.4.2', ?)",
            (python_version,),
        )
        test_files = run_pr_tests._test_files(root)
        if include_records:
            for identity, test_path in enumerate(test_files, start=1):
                connection.execute(
                    "INSERT INTO file VALUES (?, 1, ?, 'fingerprint')",
                    (identity, test_path),
                )
                connection.execute(
                    "INSERT INTO fp VALUES (?, ?, x'01', 0)",
                    (identity, identity),
                )
                connection.execute(
                    "INSERT INTO test VALUES (1, ?, '::test_case', 0.1, 0, 0, x'01')",
                    (identity,),
                )
        connection.executemany(
            "INSERT INTO metadata VALUES (?, ?)",
            (
                ("None:tests_saved", str(len(test_files) if include_records else 0)),
                ("None:tests_all", str(max(1, len(test_files)))),
            ),
        )
        connection.execute(f"PRAGMA user_version = {run_pr_tests.TESTMON_USER_VERSION}")
    cache.chmod(0o600)
    assert run_pr_tests._write_cache_manifest(root) is (
        include_records and python_version == run_pr_tests.TESTMON_PYTHON_VERSION
    )
    return cache


def _success_summary(_report):
    return run_isolated_tests.TestRunSummary(1, 0, 0, 0)


def _raise_selection_oserror(*_args):
    raise OSError("selection unavailable")


def test_전체회귀는검색을분리하고비밀환경과쓰기캐시를전달하지않는다(monkeypatch):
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
    assert all("--volume" not in command for command in test_commands)
    assert all("TESTMON_DATAFILE" not in command for command in test_commands)
    assert "SYNTHETIC_SECRET" not in calls[0][1]["env"]
    cleanup = next(command for command, _ in calls if "down" in command)
    assert any(arg.endswith("compose.search-tests.yaml") for arg in cleanup)


def test_전체회귀가실패하면검색은건너뛰고격리자원을정리한다(monkeypatch):
    calls = []
    _mock_docker(monkeypatch, calls, [1])

    assert run_isolated_tests.main() == 1

    test_commands = [command for command, _ in calls if "run" in command]
    assert len(test_commands) == 1
    assert any("down" in command for command, _ in calls)


def test_본문_필수테스트와_전체영향선택의_합집합을_중복없이_실행한다(
    monkeypatch, tmp_path
):
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    monkeypatch.setattr(
        run_isolated_tests, "__file__", str(scripts_dir / "run_isolated_tests.py")
    )
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    required = "tests/test_api_review_contract.py"
    (tmp_path / required).write_text("def test_required(): pass\n", encoding="utf-8")
    (tests_dir / "test_document_search_regression.py").write_text(
        "def test_search(): pass\n", encoding="utf-8"
    )

    with monkeypatch.context() as selection_probe:
        selection_probe.setattr(
            run_isolated_tests,
            "_run_pytest",
            lambda *_args, **_kwargs: SimpleNamespace(
                returncode=0,
                stdout="tests/test_impact.py::test_impact\n1/2 tests collected\n",
                stderr="",
            ),
        )
        compose = ["docker", "compose", "--project-name", "probe"]
        assert (
            run_isolated_tests._selected_test_count(
                compose,
                tmp_path,
                {},
                tmp_path / ".testmon",
                [required],
            )
            == 1
        )

    calls = []
    _mock_docker(monkeypatch, calls, [0, 0, 0, 0])
    monkeypatch.setattr(run_isolated_tests, "_selected_test_count", lambda *_: 1)
    monkeypatch.setattr(run_isolated_tests, "_pytest_report_summary", _success_summary)

    assert (
        run_isolated_tests.main(
            testmon=True,
            exclude_test_paths=[required],
            required_test_paths=[required],
        )
        == 0
    )

    commands = [command for command, _ in calls if "run" in command]
    assert len(commands) == 2
    impact, explicit = commands
    assert "--testmon" in impact
    assert impact[-2:] == ["--ignore", required]
    assert "--volume" in impact and impact[impact.index("--volume") + 1].endswith(":rw")
    assert "--testmon-noselect" in explicit
    assert explicit[-1] == required
    assert "--testmon" not in explicit
    assert sum(command.count(required) for command in commands) == 2
    assert all(
        any(arg.endswith("compose.search-tests.yaml") for arg in command)
        for command in commands
    )


def test_testmon_선택_0건이면_전체실행하고_실제실패는_실패로_남긴다(
    monkeypatch, tmp_path
):
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    monkeypatch.setattr(
        run_isolated_tests, "__file__", str(scripts_dir / "run_isolated_tests.py")
    )
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    required = "tests/test_required.py"
    (tmp_path / required).write_text("def test_required(): pass\n", encoding="utf-8")

    calls = []
    _mock_docker(monkeypatch, calls, [0])
    monkeypatch.setattr(run_isolated_tests, "_selected_test_count", lambda *_: 0)
    monkeypatch.setattr(run_isolated_tests, "_summary_is_complete", lambda *_: True)
    empty = tmp_path / "empty.xml"
    ElementTree.ElementTree(ElementTree.fromstring('<testsuite tests="0"/>')).write(
        empty
    )
    assert run_isolated_tests._pytest_reported_test_count(empty) == 0
    failed = tmp_path / "failed.xml"
    ElementTree.ElementTree(
        ElementTree.fromstring(
            '<testsuite tests="1" failures="1"><testcase><failure/></testcase></testsuite>'
        )
    ).write(failed)
    assert run_isolated_tests._pytest_reported_test_count(failed) is None
    collection_error = tmp_path / "collection-error.xml"
    ElementTree.ElementTree(
        ElementTree.fromstring('<testsuite tests="0" errors="1"/>')
    ).write(collection_error)
    report = run_isolated_tests._pytest_report_summary(collection_error)
    assert report is not None and report.suite_errors == 1
    assert not report.has_test_failure

    assert (
        run_isolated_tests.main(
            testmon=True,
            exclude_test_paths=[required],
            required_test_paths=[required],
        )
        == 0
    )
    fallback = [command for command, _ in calls if "run" in command]
    assert len(fallback) == 1
    assert "--testmon-noselect" in fallback[0]
    assert required not in fallback[0]
    assert "--volume" in fallback[0]

    calls.clear()
    _mock_docker(monkeypatch, calls, [0])
    monkeypatch.setattr(
        run_isolated_tests, "_selected_test_count", _raise_selection_oserror
    )
    assert (
        run_isolated_tests.main(
            testmon=True,
            exclude_test_paths=[required],
            required_test_paths=[required],
        )
        == 0
    )
    selection_error_fallback = [command for command, _ in calls if "run" in command]
    assert len(selection_error_fallback) == 1
    assert "--testmon-noselect" in selection_error_fallback[0]

    calls.clear()
    _mock_docker(monkeypatch, calls, [1, 0])
    monkeypatch.setattr(run_isolated_tests, "_selected_test_count", lambda *_: 1)
    monkeypatch.setattr(
        run_isolated_tests,
        "_pytest_report_summary",
        lambda report: (
            run_isolated_tests.TestRunSummary(1, 1, 0, 0)
            if report.name == "pytest-results.xml"
            else _success_summary(report)
        ),
    )
    assert (
        run_isolated_tests.main(
            testmon=True,
            exclude_test_paths=[required],
            required_test_paths=[required],
        )
        == 1
    )
    failed_commands = [command for command, _ in calls if "run" in command]
    assert len(failed_commands) == 2
    assert "--testmon" in failed_commands[0]
    assert "--testmon-noselect" in failed_commands[1]
    assert not any("--testmon-noselect" in command for command in failed_commands[:1])


def test_testmon_캐시가_없거나_손상되거나_불완전하거나_환경이_다르면_거부한다(
    monkeypatch, tmp_path
):
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_case.py").write_text("def test_case(): pass\n", encoding="utf-8")
    cache = tmp_path / ".testmon" / ".testmondata"

    assert not run_pr_tests._testmon_cache_is_valid(cache)

    cache.parent.mkdir(mode=0o700)
    cache.write_bytes(b"corrupt sqlite")
    cache.chmod(0o600)
    assert not run_pr_tests._testmon_cache_is_valid(cache)
    cache.unlink()

    _write_cache_fixture(tmp_path, include_records=False)
    assert not run_pr_tests._testmon_cache_is_valid(cache)
    cache.unlink()

    _write_cache_fixture(tmp_path, python_version="3.14.9")
    assert not run_pr_tests._testmon_cache_is_valid(cache)
    cache.unlink()

    target = tmp_path / "outside-cache"
    target.write_bytes(b"do not read")
    cache.symlink_to(target)
    assert not run_pr_tests._testmon_cache_is_valid(cache)

    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir(exist_ok=True)
    monkeypatch.setattr(
        run_isolated_tests, "__file__", str(scripts_dir / "run_isolated_tests.py")
    )
    required = "tests/test_case.py"
    calls = []
    _mock_docker(monkeypatch, calls, [0, 0])
    assert (
        run_isolated_tests.main(
            testmon=True,
            exclude_test_paths=[required],
            required_test_paths=[required],
        )
        == 0
    )
    full_commands = [command for command, _ in calls if "run" in command]
    assert len(full_commands) == 2
    assert all("--volume" not in command for command in full_commands)
    assert all("--testmon" not in command for command in full_commands)


def test_캐시가_없거나_손상되면_전체_회귀를_기록한다(monkeypatch, tmp_path):
    calls = []
    active_root = []

    def record_full_regression(**kwargs):
        calls.append(kwargs)
        _write_cache_fixture(active_root[0])
        return 0

    monkeypatch.setattr(
        run_pr_tests,
        "_changed_files",
        lambda *_: [("M", "app/modules/report/service.py")],
    )
    monkeypatch.setattr(
        run_pr_tests.run_isolated_tests,
        "main",
        record_full_regression,
    )

    for case in ("missing", "corrupt", "invalid-manifest"):
        root = tmp_path / case
        tests_dir = root / "tests"
        tests_dir.mkdir(parents=True)
        (tests_dir / "test_case.py").write_text(
            "def test_case(): pass\n", encoding="utf-8"
        )
        cache = root / ".testmon" / ".testmondata"
        cache.parent.mkdir(mode=0o700)
        if case == "corrupt":
            cache.write_bytes(b"corrupt sqlite")
            cache.chmod(0o600)
        elif case == "invalid-manifest":
            cache = _write_cache_fixture(root)
            manifest = cache.parent / run_pr_tests.TESTMON_MANIFEST
            manifest.write_bytes(b"\xff\xfe")
            manifest.chmod(0o600)
        output = root / "github-output"
        active_root[:] = [root]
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
        assert output.read_text(encoding="utf-8") == "cache_changed=true\n"
        assert run_pr_tests._testmon_cache_is_valid(cache, root)


def test_UTF8이_손상된_manifest는_캐시를_무효화한다(tmp_path):
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_case.py").write_text("def test_case(): pass\n", encoding="utf-8")
    cache = _write_cache_fixture(tmp_path)
    manifest = cache.parent / run_pr_tests.TESTMON_MANIFEST
    manifest.write_bytes(b"\xff\xfe")
    manifest.chmod(0o600)

    assert not run_pr_tests._testmon_cache_is_valid(cache, tmp_path)


def test_기준캐시는_전체회귀가_성공하고_manifest가_검증된_경우에만_생성한다(
    monkeypatch, tmp_path
):
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_case.py").write_text("def test_case(): pass\n", encoding="utf-8")
    calls = []

    def record_full_run(**kwargs):
        calls.append(kwargs)
        _write_cache_fixture(tmp_path)
        return 0

    monkeypatch.setattr(run_pr_tests.run_isolated_tests, "main", record_full_run)

    assert run_pr_tests.record_baseline(tmp_path) == 0
    assert calls == [{"record_testmon": True}]
    assert run_pr_tests._testmon_cache_is_valid(
        tmp_path / ".testmon" / ".testmondata", tmp_path
    )


def test_유효한_기준캐시는_다시_전체회귀하지_않는다(monkeypatch, tmp_path):
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_case.py").write_text("def test_case(): pass\n", encoding="utf-8")
    _write_cache_fixture(tmp_path)
    output = tmp_path / "github-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(
        run_pr_tests.run_isolated_tests,
        "main",
        lambda **_: (_ for _ in ()).throw(AssertionError("full regression executed")),
    )

    assert run_pr_tests.record_baseline(tmp_path) == 0
    assert output.read_text(encoding="utf-8") == "cache_changed=false\n"


def test_설명문서만_변경되면_캐시검사와_회귀를_건너뛴다(monkeypatch, tmp_path):
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_case.py").write_text("def test_case(): pass\n", encoding="utf-8")
    changes = [
        ("M", "README.md"),
        ("A", "docs/testing-guide.md"),
        ("D", "CONVENTIONS.md"),
    ]
    monkeypatch.setattr(run_pr_tests, "_changed_files", lambda *_: changes)
    monkeypatch.setattr(
        run_pr_tests,
        "_secure_testmon_storage",
        lambda *_: (_ for _ in ()).throw(AssertionError("cache inspected")),
    )
    monkeypatch.setattr(
        run_pr_tests.run_isolated_tests,
        "main",
        lambda **_: (_ for _ in ()).throw(AssertionError("regression executed")),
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
    assert output.read_text(encoding="utf-8") == "cache_changed=false\n"


def test_제품동작에_영향을_줄_수_있는_변경은_문서전용으로_분류하지_않는다():
    assert run_pr_tests._is_explanatory_docs_only(None) is False
    assert run_pr_tests._is_explanatory_docs_only([]) is False
    assert (
        run_pr_tests._is_explanatory_docs_only([("M", "docs/api/openapi.yaml")])
        is False
    )
    assert (
        run_pr_tests._is_explanatory_docs_only(
            [("M", "docs/approved_report_templates/README.md")]
        )
        is False
    )
    assert run_pr_tests._is_explanatory_docs_only([("M", "tests/README.md")]) is False
    assert (
        run_pr_tests._is_explanatory_docs_only(
            [("M", "README.md"), ("M", "pyproject.toml")]
        )
        is False
    )


def test_필수테스트_실행중_OS오류는_실패이며_캐시를_저장하지_않는다(
    monkeypatch, tmp_path
):
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    monkeypatch.setattr(
        run_isolated_tests, "__file__", str(scripts_dir / "run_isolated_tests.py")
    )
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_case.py").write_text("def test_case(): pass\n", encoding="utf-8")
    cache = _write_cache_fixture(tmp_path)
    output = tmp_path / "github-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(
        run_pr_tests,
        "_changed_files",
        lambda *_: [("M", "app/main.py")],
    )
    monkeypatch.setattr(run_isolated_tests, "_selected_test_count", lambda *_: 1)
    monkeypatch.setattr(run_isolated_tests, "_pytest_report_summary", _success_summary)
    calls = []

    def run_pytest(_compose, _root, _env, args, **_kwargs):
        calls.append(args)
        if "--testmon-noselect" in args:
            raise OSError("required tests could not start")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(run_isolated_tests, "_run_pytest", run_pytest)
    docker_calls = []
    _mock_docker(monkeypatch, docker_calls, [])

    status = run_pr_tests.main(
        body="## 🧪 관련 테스트\n- tests/test_case.py\n",
        base_sha="base",
        root=tmp_path,
    )

    assert status == 1
    assert len(calls) == 2
    assert output.read_text(encoding="utf-8") == "cache_changed=false\n"
    assert run_pr_tests._testmon_cache_is_valid(cache, tmp_path)


def test_정상_캐시는_전체테스트영향과_본문테스트를_중복없이_실행한다(
    monkeypatch, tmp_path
):
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_case.py").write_text("def test_case(): pass\n", encoding="utf-8")
    cache = _write_cache_fixture(tmp_path)
    assert run_pr_tests._testmon_cache_is_valid(cache, tmp_path)

    calls = []
    monkeypatch.setattr(
        run_pr_tests,
        "_changed_files",
        lambda *_: [("M", "app/modules/report/service.py")],
    )
    monkeypatch.setattr(run_pr_tests, "_cache_signature", lambda *_: "same-cache")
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

    assert calls == [
        {
            "testmon": True,
            "exclude_test_paths": ["tests/test_case.py"],
            "required_test_paths": ["tests/test_case.py"],
        }
    ]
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
    monkeypatch.setattr(run_pr_tests, "_testmon_cache_is_valid", lambda *_: True)
    monkeypatch.setattr(
        run_pr_tests, "_cache_signature", lambda *_: next(cache_signature)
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
    cache_dir.mkdir(mode=0o777)
    cache_file = cache_dir / ".testmondata"
    cache_file.write_bytes(b"cache")
    cache_file.chmod(0o644)
    sidecars = [cache_dir / ".testmondata-wal", cache_dir / ".testmondata-shm"]
    for sidecar in sidecars:
        sidecar.write_bytes(b"cache sidecar")
        sidecar.chmod(0o644)
    calls = []
    _mock_docker(monkeypatch, calls, [0, 0])
    monkeypatch.setattr(run_isolated_tests, "_summary_is_complete", lambda *_: True)

    assert run_isolated_tests.main(record_testmon=True) == 0

    assert cache_dir.stat().st_mode & 0o777 == 0o700
    assert cache_file.stat().st_mode & 0o777 == 0o600
    assert all(sidecar.stat().st_mode & 0o777 == 0o600 for sidecar in sidecars)
    test_env = next(kwargs["env"] for command, kwargs in calls if "run" in command)
    assert test_env["HAEJWO_TEST_UID"] == str(run_isolated_tests.os.getuid())
    assert test_env["HAEJWO_TEST_GID"] == str(run_isolated_tests.os.getgid())
    commands = [command for command, _ in calls if "run" in command]
    assert all("--volume" in command for command in commands)
    assert all(
        command[command.index("--volume") + 1].endswith(":rw") for command in commands
    )
