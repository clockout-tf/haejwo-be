"""PDF 렌더러 글꼴 설정과 한글 문자 범위를 검증한다."""

from io import BytesIO
from pathlib import Path

import pytest
import reportlab
from pypdf import PdfReader
from reportlab.pdfbase.ttfonts import TTFont

from app.core.config import Config
from app.core.exceptions import AppError
from app.modules.report.renderer import PdfRenderer

NON_KOREAN_FONT = Path(reportlab.__file__).parent / "fonts" / "Vera.ttf"


def test_일반_글꼴_파일을_읽을_수_없으면_설정_이름과_함께_실패한다(
    validate_pdf_test_fonts,
):
    _, bold = validate_pdf_test_fonts
    with pytest.raises(ValueError, match="PDF_FONT_REGULAR"):
        PdfRenderer("/missing/NotoSansKR-Regular.ttf", bold)


def test_굵은_글꼴_파일을_읽을_수_없으면_설정_이름과_함께_실패한다(
    validate_pdf_test_fonts,
):
    regular, _ = validate_pdf_test_fonts
    with pytest.raises(ValueError, match="PDF_FONT_BOLD"):
        PdfRenderer(regular, "/missing/NotoSansKR-Bold.ttf")


@pytest.mark.parametrize("setting", ["PDF_FONT_REGULAR", "PDF_FONT_BOLD"])
def test_일반과_굵은_글꼴은_전체_한글_음절을_지원해야_한다(
    setting, validate_pdf_test_fonts
):
    regular, bold = validate_pdf_test_fonts
    other = str(NON_KOREAN_FONT)
    fonts = (other, bold) if setting == "PDF_FONT_REGULAR" else (regular, other)
    with pytest.raises(ValueError, match=setting):
        PdfRenderer(*fonts)


def test_Noto_Sans_KR_일반과_굵은_글꼴은_완성형_한글_전체_범위를_포함한다(
    validate_pdf_test_fonts,
):
    regular, bold = validate_pdf_test_fonts
    for name, path in (
        ("CoverageRegular", regular),
        ("CoverageBold", bold),
    ):
        glyphs = TTFont(name, path).face.charWidths
        assert all(codepoint in glyphs for codepoint in range(0xAC00, 0xD7A4))


def test_ttf가_아닌_글꼴_파일은_설정_이름과_함께_실패한다(
    tmp_path, validate_pdf_test_fonts
):
    _, bold = validate_pdf_test_fonts
    invalid_font = tmp_path / "invalid-font.ttf"
    invalid_font.write_bytes(b"not a font")

    with pytest.raises(ValueError, match="PDF_FONT_REGULAR"):
        PdfRenderer(str(invalid_font), bold)


def test_Noto_Sans_KR_일반과_굵은_글꼴로_한글을_렌더링하고_pdf에서_추출한다(
    validate_pdf_test_fonts,
):
    regular, bold = validate_pdf_test_fonts
    renderer = PdfRenderer(regular, bold)
    pdf = renderer.render(
        "한글 보고서",
        {
            "sections": [
                {
                    "order": 1,
                    "title": "범위 검증",
                    "text": "가나다라마바사아자차카타파하 한글 보고서",
                }
            ],
            "followups": [],
        },
        "작성자",
    )

    text = "\n".join(page.extract_text() for page in PdfReader(BytesIO(pdf)).pages)
    assert "한글 보고서" in text
    assert "범위 검증" in text
    assert "작성자: 작성자" in text


def test_Noto_Sans_KR은_지원하지_않는_아래첨자_숫자를_같은_글꼴로_표현한다(
    validate_pdf_test_fonts,
):
    regular, bold = validate_pdf_test_fonts
    renderer = PdfRenderer(regular, bold)
    pdf = renderer.render(
        "수식 보고서",
        {
            "sections": [
                {
                    "order": 1,
                    "title": "문항",
                    "text": "log₂8 + log₂4 계산해주세요",
                }
            ],
            "followups": [],
        },
        "작성자",
    )

    text = "".join(page.extract_text() for page in PdfReader(BytesIO(pdf)).pages)
    assert "log28+log24계산해주세요" in "".join(text.split())
    assert "log₂" not in text


def test_기본_PDF_글꼴은_Google_Noto_Sans_KR을_임베드한다(monkeypatch):
    monkeypatch.delenv("PDF_FONT_REGULAR", raising=False)
    monkeypatch.delenv("PDF_FONT_BOLD", raising=False)
    config = Config(_env_file=None)
    renderer = PdfRenderer(config.pdf_font_regular, config.pdf_font_bold)
    pdf = renderer.render(
        "한글 보고서",
        {
            "sections": [
                {
                    "order": 1,
                    "title": "Noto 폰트 확인",
                    "text": "가나다라마바사아자차카타파하",
                }
            ],
            "followups": [],
        },
        "작성자",
    )

    reader = PdfReader(BytesIO(pdf))
    embedded_fonts = []
    for font_ref in reader.pages[0]["/Resources"]["/Font"].get_object().values():
        font = font_ref.get_object()
        descriptor = font.get("/FontDescriptor")
        if descriptor is None:
            continue
        descriptor = descriptor.get_object()
        if "/FontFile2" in descriptor:
            embedded_fonts.append(str(font.get("/BaseFont")))

    text = "\n".join(page.extract_text() for page in reader.pages)
    assert any("NotoSansKR" in name for name in embedded_fonts)
    assert "한글 보고서" in text


def test_한글_지원_글꼴이어도_문서별_미지원_문자는_계속_차단한다(
    validate_pdf_test_fonts,
):
    regular, bold = validate_pdf_test_fonts
    renderer = PdfRenderer(regular, bold)
    body = {
        "sections": [
            {
                "order": 1,
                "title": "범위 외 문자",
                "text": "지원하지 않는 문자: 🧠",
            }
        ],
        "followups": [],
    }

    with pytest.raises(AppError) as error:
        renderer.render("한글 보고서", body, "작성자")

    assert error.value.info["code"] == "INVALID_CONTENT"
