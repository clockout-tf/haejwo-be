"""실제 Noto Sans KR PDF 테스트용 글꼴을 검증한다."""

import os
import struct
from pathlib import Path

import pytest
from reportlab.pdfbase.ttfonts import TTFError, TTFont


def pdf_font_paths() -> tuple[str, str]:
    font_directory = Path(__file__).resolve().parents[2] / "app" / "fonts"
    regular = os.environ.get(
        "PDF_FONT_REGULAR", str(font_directory / "NotoSansKR-Regular.ttf")
    )
    bold = os.environ.get("PDF_FONT_BOLD", str(font_directory / "NotoSansKR-Bold.ttf"))
    for setting, path, style in (
        ("PDF_FONT_REGULAR", regular, b"Regular"),
        ("PDF_FONT_BOLD", bold, b"Bold"),
    ):
        if not Path(path).is_file():
            pytest.fail(f"{setting}에 Noto Sans KR 글꼴 파일 경로를 지정하세요.")
        try:
            font = TTFont(f"Test{style.decode()}", path)
        except OSError, TTFError, struct.error:
            pytest.fail(f"{setting}에서 Noto Sans KR 글꼴 파일을 읽을 수 없습니다.")
        if font.face.familyName != b"Noto Sans KR" or font.face.styleName != style:
            pytest.fail(
                f"{setting}에는 실제 Noto Sans KR {style.decode()} 글꼴이 필요합니다."
            )
    return regular, bold
