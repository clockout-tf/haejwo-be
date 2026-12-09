"""PR 본문에 명시된 테스트 파일을 격리 환경에서 실행한다."""

import os
import re
from pathlib import Path

from scripts import run_isolated_tests

ROOT = Path(__file__).resolve().parent.parent
SECTION = "## 🧪 관련 테스트"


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


if __name__ == "__main__":
    try:
        tests = selected_tests(os.environ.get("PR_BODY", ""))
    except ValueError as error:
        raise SystemExit(str(error)) from error
    raise SystemExit(run_isolated_tests.main(test_paths=tests))
