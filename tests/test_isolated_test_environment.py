"""실제 설정을 격리하고 실행 실패 후에도 테스트 자원을 정리한다."""

from types import SimpleNamespace

from scripts import run_isolated_tests


def test_테스트_실패시에도_격리_자원을_정리하고_비밀값을_전달하지_않는다(monkeypatch):
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(returncode=1 if "up" in command else 0)

    monkeypatch.setenv("SYNTHETIC_SECRET", "not-forwarded")
    monkeypatch.setattr(run_isolated_tests.subprocess, "run", run)

    assert run_isolated_tests.main() == 1
    assert len(calls) == 2
    assert "up" in calls[0][0] and "down" in calls[1][0]
    assert "--env-file" in calls[0][0] and "/dev/null" in calls[0][0]
    assert "SYNTHETIC_SECRET" not in calls[0][1]["env"]
    assert "--volumes" not in calls[1][0]


def test_테스트_종료후_격리_자원_정리가_실패하면_실패로_보고한다(monkeypatch):
    def run(command, **kwargs):
        return SimpleNamespace(returncode=1 if "down" in command else 0)

    monkeypatch.setattr(run_isolated_tests.subprocess, "run", run)
    assert run_isolated_tests.main() == 1
