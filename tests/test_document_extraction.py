"""문서 추출의 구조와 원문 위치를 검증한다."""

import os
from io import BytesIO
from pathlib import Path

import pytest
from docx import Document
from pypdf import PdfReader, PdfWriter
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

from app.core.adapters import DoclingAdapter
from app.core.exceptions import AppError
from app.modules.document.extraction import (
    catalog,
    docx_extract,
    pdf_docling_extract,
    pdf_page_extract,
    txt_extract,
)


def _docx_bytes() -> bytes:
    document = Document()
    document.add_paragraph("첫 문단: 보고서 2026년 11월!")
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "항목 #1"
    table.cell(0, 1).text = "금액 ₩12,300"
    table.cell(1, 0).text = "병합 셀"
    table.cell(1, 0).merge(table.cell(1, 1))
    document.add_paragraph("마지막 문단 (완료).")
    stream = BytesIO()
    document.save(stream)
    return stream.getvalue()


def _pdf_bytes(text: str = "한글 PDF 2026 · #완료") -> bytes:
    stream = BytesIO()
    canvas = Canvas(stream)
    canvas.drawString(72, 720, text)
    canvas.save()
    return stream.getvalue()


def _korean_pdf_bytes() -> bytes:
    font_path = next(
        (
            path
            for path in (
                os.environ.get("PDF_FONT_REGULAR"),
                "/usr/share/fonts/truetype/nanum/NanumGothic.ttf",
                "/System/Library/Fonts/Supplemental/AppleGothic.ttf",
            )
            if path and Path(path).is_file()
        ),
        None,
    )
    if font_path is None:
        pytest.skip("PDF_FONT_REGULAR 또는 한글 지원 글꼴이 필요함")
    if "extraction-korean" not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont("extraction-korean", font_path))
    stream = BytesIO()
    canvas = Canvas(stream)
    canvas.setFont("extraction-korean", 12)
    canvas.drawString(72, 720, "한글 문서 2026년 ₩12,300 · #완료!")
    canvas.save()
    return stream.getvalue()


def _structured_pdf_bytes() -> bytes:
    stream = BytesIO()
    canvas = Canvas(stream)
    canvas.drawString(72, 760, "Quarterly report 2026: revenue +12%")
    canvas.drawString(72, 730, "Approved amount: $12,300")
    for y in (690, 660, 630):
        canvas.line(72, y, 360, y)
    for x in (72, 216, 360):
        canvas.line(x, 690, x, 630)
    for x, y, text in (
        (80, 670, "Item"),
        (224, 670, "Value"),
        (80, 640, "Users"),
        (224, 640, "1,245"),
    ):
        canvas.drawString(x, y, text)
    canvas.save()
    return stream.getvalue()


def _multipage_pdf_bytes() -> bytes:
    stream = BytesIO()
    canvas = Canvas(stream)
    canvas.drawString(72, 720, "Page one body 2026")
    canvas.showPage()
    canvas.drawString(72, 720, "Page two must not disappear #2")
    canvas.save()
    return stream.getvalue()


def test_txt_문단순서와문자및원문위치를보존한다() -> None:
    result = txt_extract("첫 줄 2026년 #1\n둘째 줄: 완료!\n".encode())

    assert result.text == "첫 줄 2026년 #1\n둘째 줄: 완료!\n"
    assert result.blocks == [
        {
            "kind": "paragraph",
            "locator": "paragraph:1",
            "paragraph": 1,
            "text": "첫 줄 2026년 #1",
        },
        {
            "kind": "paragraph",
            "locator": "paragraph:2",
            "paragraph": 2,
            "text": "둘째 줄: 완료!",
        },
    ]
    assert catalog(
        {
            "extraction_version": "v2",
            "extraction_metadata": result.metadata("text/plain"),
        }
    ) == [
        {"locator": "paragraph:1", "text": "첫 줄 2026년 #1"},
        {"locator": "paragraph:2", "text": "둘째 줄: 완료!"},
    ]


def test_docx_문단표좌표와병합셀을보존한다() -> None:
    result = docx_extract(_docx_bytes())

    assert [
        block["text"] for block in result.blocks if block["kind"] == "paragraph"
    ] == [
        "첫 문단: 보고서 2026년 11월!",
        "마지막 문단 (완료).",
    ]
    cells = [block for block in result.blocks if block["kind"] == "cell"]
    assert [(c["row"], c["column"], c["text"]) for c in cells] == [
        (1, 1, "항목 #1"),
        (1, 2, "금액 ₩12,300"),
        (2, 1, "병합 셀"),
    ]
    assert cells[-1]["row_span"] == 1
    assert cells[-1]["column_span"] == 2
    assert cells[-1]["locator"] == "table:1/row:2/column:1"
    assert [block["kind"] for block in result.blocks] == [
        "paragraph",
        "cell",
        "cell",
        "cell",
        "paragraph",
    ]


def test_pdf_페이지결과에구조불확실성제한을표시한다() -> None:
    result = pdf_page_extract(_korean_pdf_bytes())

    assert len(result.blocks) == 1
    assert result.blocks[0]["kind"] == "page"
    assert result.blocks[0]["locator"] == "page:1"
    assert result.text == "한글 문서 2026년 ₩12,300 · #완료!"
    assert result.limitations == [
        "PDF page text only: table cells and exact reading order are not certified."
    ]


def test_pdf_암호화손상빈본문은실패한다() -> None:
    writer = PdfWriter()
    writer.append(PdfReader(BytesIO(_pdf_bytes())))
    writer.encrypt("test-password")
    encrypted = BytesIO()
    writer.write(encrypted)

    adapter = DoclingAdapter()
    for data in (encrypted.getvalue(), b"not a pdf", _pdf_bytes("   ")):
        with pytest.raises(AppError) as error:
            adapter.extract(data, "source.pdf", "application/pdf")
        assert error.value.info["code"] == "EXTRACTION_FAILED"


def test_adapter_지원하지않는형식과손상된docx를실패로표시한다() -> None:
    adapter = DoclingAdapter()

    for data, name in ((b"x", "source.csv"), (b"broken", "source.docx")):
        with pytest.raises(AppError) as error:
            adapter.extract(data, name, "application/octet-stream")
        assert error.value.info["code"] == (
            "UNSUPPORTED_FORMAT" if name.endswith(".csv") else "EXTRACTION_FAILED"
        )


def test_docling_구조근거가불확실하면페이지결과로돌아간다() -> None:
    fallback = pdf_page_extract(_pdf_bytes())

    class UnlocatedDocument:
        def iterate_items(self):
            return [(type("Item", (), {"text": "근거 없는 문단", "prov": []})(), 0)]

    result = pdf_docling_extract(UnlocatedDocument(), fallback)

    assert result == fallback
    assert result.blocks[0]["locator"] == "page:1"
    assert result.limitations == fallback.limitations


def test_docling_페이지문단표셀및병합좌표를보존한다() -> None:
    fallback = pdf_page_extract(_pdf_bytes("source #1 2026 table 12"))

    class Provenance:
        page_no = 1

    class Cell:
        def __init__(self, text: str, row: int, col: int, row_end: int, col_end: int):
            self.text = text
            self.start_row_offset_idx = row
            self.start_col_offset_idx = col
            self.end_row_offset_idx = row_end
            self.end_col_offset_idx = col_end
            self.row_span = row_end - row
            self.col_span = col_end - col

    class Paragraph:
        text = "source #1 2026"
        prov = [Provenance()]

    class Table:
        prov = [Provenance()]
        data = type(
            "Data",
            (),
            {
                "num_rows": 2,
                "num_cols": 2,
                "table_cells": [
                    Cell("source #1", 0, 0, 1, 1),
                    Cell("table 12", 1, 0, 2, 2),
                ],
            },
        )()

    class LocatedDocument:
        def iterate_items(self):
            return [(Paragraph(), 0), (Table(), 0)]

    result = pdf_docling_extract(LocatedDocument(), fallback)

    assert [block["locator"] for block in result.blocks] == [
        "page:1/paragraph:1",
        "page:1/table:1/row:1/column:1",
        "page:1/table:1/row:2/column:1",
    ]
    assert result.blocks[-1]["column_span"] == 2
    assert result.limitations == []


def test_페이지일부구조추출이면전체본문을페이지결과로보존한다() -> None:
    fallback = pdf_page_extract(_multipage_pdf_bytes())

    class Provenance:
        page_no = 1

    class PartialDocument:
        def iterate_items(self):
            return [
                (
                    type(
                        "Paragraph",
                        (),
                        {"text": "Page one body 2026", "prov": [Provenance()]},
                    )(),
                    0,
                )
            ]

    result = pdf_docling_extract(PartialDocument(), fallback)

    assert result.blocks == fallback.blocks
    assert "Page two must not disappear #2" in result.text
    assert result.limitations == fallback.limitations


@pytest.mark.parametrize(
    ("cells", "num_rows", "num_cols"),
    [
        ([(0, 0, 2, 2), (1, 1, 1, 1)], 2, 2),  # span 겹침
        ([(-1, 0, 1, 1)], 2, 2),  # 음수 좌표
        ([(2, 0, 1, 1)], 2, 2),  # 선언한 행 범위 초과
        ([(0, 2, 1, 1)], 2, 2),  # 선언한 열 범위 초과
        ([(0, 0, 10**9, 1)], 2, 2),  # 거대한 span
        ([(0, 0, 1, 1)], 0, 2),  # 신뢰할 수 없는 표 크기
    ],
)
def test_docling_겹치거나표크기를벗어난좌표는페이지결과로돌아간다(
    cells, num_rows, num_cols
) -> None:
    fallback = pdf_page_extract(_pdf_bytes(" ".join("table cell" for _ in cells)))

    class Provenance:
        page_no = 1

    class Cell:
        def __init__(self, row, col, row_span, col_span):
            self.start_row_offset_idx = row
            self.start_col_offset_idx = col
            self.row_span = row_span
            self.col_span = col_span
            self.text = "table cell"

    table = type(
        "Table",
        (),
        {
            "prov": [Provenance()],
            "data": type(
                "Data",
                (),
                {
                    "num_rows": num_rows,
                    "num_cols": num_cols,
                    "table_cells": [Cell(*coords) for coords in cells],
                },
            )(),
        },
    )()
    document = type("Document", (), {"iterate_items": lambda self: [(table, 0)]})()

    assert pdf_docling_extract(document, fallback) == fallback


def test_실제_docling_pdf문단과표셀좌표를검증한다() -> None:
    pytest.importorskip("docling", reason="models 추가 의존성 설치 환경에서만 실행")
    result = DoclingAdapter().extract(
        _structured_pdf_bytes(), "fixture.pdf", "application/pdf"
    )

    paragraphs = [block for block in result.blocks if block["kind"] == "paragraph"]
    cells = [block for block in result.blocks if block["kind"] == "cell"]
    assert result.limitations == []
    assert len(paragraphs) == 1
    assert paragraphs[0]["locator"] == "page:1/paragraph:1"
    assert "Quarterly report 2026" in paragraphs[0]["text"]
    assert [(cell["row"], cell["column"], cell["text"]) for cell in cells] == [
        (1, 1, "Item"),
        (1, 2, "Value"),
        (2, 1, "Users"),
        (2, 2, "1,245"),
    ]
    assert all(cell["page"] == 1 for cell in cells)
    assert all(cell["row_span"] == cell["column_span"] == 1 for cell in cells)
    korean_result = DoclingAdapter().extract(
        _korean_pdf_bytes(), "korean-fixture.pdf", "application/pdf"
    )
    assert korean_result.text == "한글 문서 2026년 ₩12,300 · #완료!"
