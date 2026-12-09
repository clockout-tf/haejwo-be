"""실제 설정을 격리하고 실행 실패 후에도 테스트 자원을 정리한다."""

from types import SimpleNamespace

import pytest

from scripts import run_isolated_tests
from tests import document_search_regression


def test_테스트_실패시에도_격리_자원을_정리하고_비밀값을_전달하지_않는다(monkeypatch):
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(returncode=1 if "up" in command else 0)

    monkeypatch.setenv("SYNTHETIC_SECRET", "not-forwarded")
    monkeypatch.setattr(run_isolated_tests.subprocess, "run", run)

    assert run_isolated_tests.main() == 1
    assert len(calls) == 6
    assert "up" in calls[0][0] and "down" in calls[1][0]
    assert "compose.search-tests.yaml" in {
        arg.rsplit("/", 1)[-1] for arg in calls[0][0]
    }
    assert "--env-file" in calls[0][0] and "/dev/null" in calls[0][0]
    assert "SYNTHETIC_SECRET" not in calls[0][1]["env"]
    assert "--volumes" not in calls[1][0]


def test_검색만_실행해도_같은_격리_구성을_사용한다(monkeypatch):
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(run_isolated_tests.subprocess, "run", run)

    assert run_isolated_tests.main(search_only=True) == 0
    assert "compose.search-tests.yaml" in {arg.rsplit("/", 1)[-1] for arg in calls[0]}
    assert "run" in calls[0] and "up" not in calls[0]
    assert calls[0][-1] == "tests/document_search_regression.py"
    assert "down" in calls[1]


def test_선택한_테스트만_실행할때는_불필요한_검색_서버를_띄우지_않는다(monkeypatch):
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(run_isolated_tests.subprocess, "run", run)
    assert run_isolated_tests.main(test_paths=["tests/test_service_ops_api.py"]) == 0
    assert "compose.search-tests.yaml" not in {
        arg.rsplit("/", 1)[-1] for arg in calls[0]
    }
    assert calls[0][-1] == "tests/test_service_ops_api.py"
    assert "run" in calls[0] and "down" in calls[1]


def test_검색_테스트를_선택하면_격리된_검색_서버를_사용한다(monkeypatch):
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(run_isolated_tests.subprocess, "run", run)
    assert (
        run_isolated_tests.main(test_paths=["tests/document_search_regression.py"]) == 0
    )
    assert "compose.search-tests.yaml" in {arg.rsplit("/", 1)[-1] for arg in calls[0]}


def test_테스트_종료후_격리_자원_정리가_실패하면_실패로_보고한다(monkeypatch):
    def run(command, **kwargs):
        return SimpleNamespace(returncode=1 if "down" in command else 0)

    monkeypatch.setattr(run_isolated_tests.subprocess, "run", run)
    assert run_isolated_tests.main() == 1


def test_테스트_이미지는_생성한_이름만_삭제하고_다른_태그를_유지한다(monkeypatch):
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(run_isolated_tests.secrets, "token_hex", lambda _: "abc123")
    monkeypatch.setattr(run_isolated_tests.subprocess, "run", run)

    assert run_isolated_tests.main() == 0
    down = next(command for command in calls if "down" in command)
    assert "--rmi" not in down
    removed_images = [
        command[-1] for command in calls if command[1:3] == ["image", "rm"]
    ]
    assert removed_images == [
        "haejwo-test-abc123-tests:latest",
        "haejwo-test-abc123-elasticsearch:latest",
    ]


@pytest.mark.parametrize(
    ("url", "cluster"),
    [
        ("https://search.example.test:9200", "haejwo-test-012345abcdef"),
        ("http://127.0.0.1:9200", "development"),
        ("http://127.0.0.1:9200", ""),
    ],
)
def test_검색_회귀는_격리_설정이_아니면_연결하지_않는다(monkeypatch, url, cluster):
    attempted = []
    monkeypatch.setenv("HAEJWO_TEST_ELASTICSEARCH_URL", url)
    monkeypatch.setenv("HAEJWO_TEST_ELASTICSEARCH_CLUSTER", cluster)
    monkeypatch.setattr(document_search_regression, "DocumentIndex", attempted.append)

    with pytest.raises(pytest.fail.Exception, match="격리된 Elasticsearch"):
        document_search_regression._isolated_document_index()

    assert not attempted


def test_검색_회귀는_실제_클러스터가_격리_실행과_다르면_중단한다(monkeypatch):
    closed = []
    client = SimpleNamespace(
        info=lambda: {"cluster_name": "haejwo-development"},
        close=lambda: closed.append(True),
    )
    monkeypatch.setenv("HAEJWO_TEST_ELASTICSEARCH_URL", "http://127.0.0.1:9200")
    monkeypatch.setenv("HAEJWO_TEST_ELASTICSEARCH_CLUSTER", "haejwo-test-012345abcdef")
    monkeypatch.setattr(
        document_search_regression,
        "DocumentIndex",
        lambda url: SimpleNamespace(client=client),
    )

    with pytest.raises(pytest.fail.Exception, match="클러스터 이름"):
        document_search_regression._isolated_document_index()

    assert closed == [True]
