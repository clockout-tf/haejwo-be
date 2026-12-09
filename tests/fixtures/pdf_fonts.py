"""실제 나눔고딕 PDF 테스트용 글꼴을 검증한다."""

import os
import struct
from pathlib import Path

import pytest
from reportlab.pdfbase.ttfonts import TTFError, TTFont


def nanum_font_paths() -> tuple[str, str]:
    regular = os.environ.get(
        "PDF_FONT_REGULAR", "/usr/share/fonts/truetype/nanum/NanumGothic.ttf"
    )
    bold = os.environ.get(
        "PDF_FONT_BOLD", "/usr/share/fonts/truetype/nanum/NanumGothicBold.ttf"
    )
    for setting, path, style in (
        ("PDF_FONT_REGULAR", regular, b"Regular"),
        ("PDF_FONT_BOLD", bold, b"Bold"),
    ):
        if not Path(path).is_file():
            pytest.fail(f"{setting}에 나눔고딕 글꼴 파일 경로를 지정하세요.")
        try:
            font = TTFont(f"Test{style.decode()}", path)
        except OSError, TTFError, struct.error:
            pytest.fail(f"{setting}에서 나눔고딕 글꼴 파일을 읽을 수 없습니다.")
        if font.face.familyName != b"NanumGothic" or font.face.styleName != style:
            pytest.fail(
                f"{setting}에는 실제 나눔고딕 {style.decode()} 글꼴이 필요합니다."
            )
    return regular, bold
