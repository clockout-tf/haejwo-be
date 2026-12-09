"""예상 밖 렌더러 오류는 설정 오류로 숨기지 않는다."""

from pathlib import Path

import pytest

import app.modules.report.renderer as renderer
import tests.fixtures.pdf_fonts as pdf_fonts
from tests.fixtures.pdf_fonts import nanum_font_paths


def test_예상하지못한_글꼴로더_오류를그대로전달한다(monkeypatch):
    regular, _ = nanum_font_paths()

    def fail_unexpectedly(*_args):
        raise RuntimeError("programming error")

    monkeypatch.setattr(renderer, "TTFont", fail_unexpectedly)

    with pytest.raises(RuntimeError, match="programming error"):
        renderer.PdfRenderer(regular, regular)


def test_시험용_글꼴로더의_예상밖_오류를그대로전달한다(monkeypatch):
    def fail_unexpectedly(*_args):
        raise RuntimeError("programming error")

    monkeypatch.setattr(pdf_fonts, "TTFont", fail_unexpectedly)

    with pytest.raises(RuntimeError, match="programming error"):
        nanum_font_paths()


def test_시험용_글꼴이_손상되면_설정오류로안내한다(monkeypatch, tmp_path):
    regular, _ = nanum_font_paths()
    truncated = tmp_path / "truncated-nanum.ttf"
    truncated.write_bytes(Path(regular).read_bytes()[:1024])
    monkeypatch.setenv("PDF_FONT_REGULAR", str(truncated))

    with pytest.raises(pytest.fail.Exception, match="PDF_FONT_REGULAR"):
        nanum_font_paths()


@pytest.mark.parametrize("truncate_to", [1024, "half"])
def test_손상된_나눔고딕_TTF는_설정오류로안내한다(tmp_path, truncate_to):
    regular, bold = nanum_font_paths()
    source = Path(regular).read_bytes()
    length = truncate_to if isinstance(truncate_to, int) else len(source) // 2
    truncated = tmp_path / "truncated-nanum.ttf"
    truncated.write_bytes(source[:length])

    with pytest.raises(ValueError, match="PDF_FONT_REGULAR"):
        renderer.PdfRenderer(str(truncated), bold)
