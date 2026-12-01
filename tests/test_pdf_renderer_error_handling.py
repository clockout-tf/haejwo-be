"""예상 밖 렌더러 오류는 설정 오류로 숨기지 않는다."""

from pathlib import Path

import pytest

import app.modules.report.renderer as renderer
from tests.fixtures.pdf_fonts import nanum_font_paths


def test_예상하지못한_글꼴로더_오류를그대로전달한다(monkeypatch):
    regular, _ = nanum_font_paths()

    def fail_unexpectedly(*_args):
        raise RuntimeError("programming error")

    monkeypatch.setattr(renderer, "TTFont", fail_unexpectedly)

    with pytest.raises(RuntimeError, match="programming error"):
        renderer.PdfRenderer(regular, regular)


@pytest.mark.parametrize("truncate_to", [1024, "half"])
def test_손상된_나눔고딕_TTF는_설정오류로안내한다(tmp_path, truncate_to):
    regular, bold = nanum_font_paths()
    source = Path(regular).read_bytes()
    length = truncate_to if isinstance(truncate_to, int) else len(source) // 2
    truncated = tmp_path / "truncated-nanum.ttf"
    truncated.write_bytes(source[:length])

    with pytest.raises(ValueError, match="PDF_FONT_REGULAR"):
        renderer.PdfRenderer(str(truncated), bold)
