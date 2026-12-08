"""AI 예산 계산의 모듈 의존 방향을 검증한다."""

import ast
from pathlib import Path

import pytest

from app.core.config import Config


def test_운영_환경은_일월_ai_비용_한도_설정없이는_시작할수없다() -> None:
    config = Config(_env_file=None, app_env="production")

    with pytest.raises(RuntimeError, match="AI 일·월 사용자 비용 한도 설정"):
        config.validate_runtime()


def test_실제_openai를_사용하는_개발환경도_일월_ai_비용_한도가_필요하다() -> None:
    config = Config(
        _env_file=None,
        app_env="development",
        use_test_adapters=False,
        openai_api_key="fixture-key",
    )

    with pytest.raises(RuntimeError, match="AI 일·월 사용자 비용 한도"):
        config.validate_runtime()


def test_예산_계산은_업무_모듈에_의존하지_않는다() -> None:
    source = Path(__file__).resolve().parents[1] / "app/core/ai_budget.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    imports = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imports.append(node.module)
            if node.module == "app":
                imports.extend(f"app.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Import):
            imports.extend(alias.name for alias in node.names)
    assert not any(
        name == "app.modules" or name.startswith("app.modules.") for name in imports
    )
