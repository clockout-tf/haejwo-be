"""격리 회귀 실행기의 선택·환경·정리를 검증한다."""

from types import SimpleNamespace
from xml.etree import ElementTree

from scripts import run_isolated_tests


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
