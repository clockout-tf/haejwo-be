from io import BytesIO

from pypdf import PdfReader
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics

from app.modules.report.renderer import PdfRenderer
from tests.fixtures.pdf_fonts import pdf_font_paths


def test_한글_표_다페이지_pdf는_a4와_각_페이지_작성자를_포함한다():
    regular, bold = pdf_font_paths()
    renderer = PdfRenderer(regular, bold)
    rows = [
        [
            f"항목 {number}",
            f"긴 설명 {number}: " + "업무 진행 상황과 검토 결과를 기록합니다. " * 5,
        ]
        for number in range(1, 91)
    ]
    data = renderer.render(
        "한글 보고서 제목",
        {
            "sections": [
                {
                    "order": 1,
                    "title": "표와 긴 문장",
                    "text": "검토자가 확인할 한글 문장입니다. " * 30,
                    "tables": [{"headers": ["구분", "상세 내용"], "rows": rows}],
                }
            ],
            "followups": [],
        },
        "김 보고서 작성자",
    )

    pdf = PdfReader(BytesIO(data))
    assert len(pdf.pages) > 1
    assert all(
        abs(float(page.mediabox.width) - A4[0]) < 1
        and abs(float(page.mediabox.height) - A4[1]) < 1
        for page in pdf.pages
    )
    for page in pdf.pages:
        text = page.extract_text()
        assert "작성자: 김 보고서 작성자" in text
        assert "항목" in text or "구분" in text
        positions = []
        page.extract_text(
            visitor_text=lambda text, cm, tm, _font, _size: positions.append(
                (text, cm[4] + tm[4], cm[5] + tm[5])
            )
        )
        watermark = [p for p in positions if "작성자:" in p[0]]
        content = [p for p in positions if p[0].strip() and "작성자:" not in p[0]]
        assert len(watermark) == 1
        _, watermark_x, watermark_y = watermark[0]
        watermark_right = watermark_x + pdfmetrics.stringWidth(
            "작성자: 김 보고서 작성자", "NotoSansKR", 9
        )
        assert abs(watermark_right - (float(page.mediabox.width) - 18 * mm)) < 2
        assert 10 < watermark_y < 55
        assert min(p[2] for p in content) > watermark_y + 10
    combined = "\n".join(page.extract_text() for page in pdf.pages)
    assert "한글 보고서 제목" in combined
    assert "항목 90" in combined
