"""AI 예산 계산의 모듈 의존 방향을 검증한다."""

import ast
from pathlib import Path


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
