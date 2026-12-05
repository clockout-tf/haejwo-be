"""PR에서 명시한 테스트만 안전하게 선택한다."""

import pytest

from scripts.run_pr_tests import selected_tests


def test_관련_테스트_목차에서_파일을_선택하고_중복을_제거한다(tmp_path):
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_usage.py").touch()
    body = """## 🧪 관련 테스트

- `tests/test_usage.py`
- tests/test_usage.py

## 기타
- tests/ignored.py
"""
    assert selected_tests(body, tmp_path) == ["tests/test_usage.py"]


@pytest.mark.parametrize(
    "body",
    [
        "",
        "## 🧪 관련 테스트\n- tests/../secret.py",
        "## 🧪 관련 테스트\n- tests/test_missing.py",
        "## 🧪 관련 테스트\n- tests/test_usage.py; echo unsafe",
    ],
)
def test_테스트_목록이_없거나_유효하지_않으면_실패한다(body, tmp_path):
    with pytest.raises(ValueError):
        selected_tests(body, tmp_path)
