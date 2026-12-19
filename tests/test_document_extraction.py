"""문서 추출의 구조와 원문 위치를 검증한다."""

import base64
from io import BytesIO
from zipfile import ZipFile

import pytest
from docx import Document
from pypdf import PdfReader, PdfWriter
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

from app.core.exceptions import AppError
from app.platform.document_extraction import PdfPlumberAdapter
from tests.fixtures.pdf_fonts import pdf_font_paths


@pytest.mark.parametrize(
    ("name", "media", "data"),
    [
        ("billing.csv", "text/csv; charset=utf-8", b"service,cost\ncompute,12\n"),
        (
            "billing.CSV",
            "application/octet-stream",
            b"\xef\xbb\xbfservice,cost\ncompute,12\n",
        ),
        ("data.json", "application/json", b'{"cost":12}'),
        ("data.jsonl", "application/x-ndjson", b'{"cost":12}\n'),
    ],
)
def test_structured_input_is_extracted_as_one_block(
    name: str, media: str, data: bytes
) -> None:
    result = PdfPlumberAdapter().extract(data, name, media)
    assert result.text == data.decode("utf-8-sig")
    assert len(result.blocks) == 1
    assert result.blocks[0]["text"] == result.text


@pytest.mark.parametrize("data", [b"", b" \n", b"a\x00b", b"\xff"])
def test_structured_input_rejects_invalid_text(data: bytes) -> None:
    with pytest.raises(AppError) as error:
        PdfPlumberAdapter().extract(data, "billing.csv", "text/csv")
    assert error.value.info["code"] == "EXTRACTION_FAILED"


def test_structured_input_rejects_mismatched_media() -> None:
    with pytest.raises(AppError) as error:
        PdfPlumberAdapter().extract(
            b"service,cost\ncompute,12", "billing.csv", "application/pdf"
        )
    assert error.value.info["code"] == "UNSUPPORTED_FORMAT"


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


def _korean_pdf_bytes() -> bytes:
    font_path, _ = pdf_font_paths()
    if "extraction-korean" not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont("extraction-korean", font_path))
    stream = BytesIO()
    canvas = Canvas(stream)
    canvas.setFont("extraction-korean", 12)
    canvas.drawString(72, 720, "한글 문서 2026년 ₩12,300 · #완료!")
    canvas.save()
    return stream.getvalue()


def _grid_pdf_bytes() -> bytes:
    stream = BytesIO()
    canvas = Canvas(stream, pagesize=A4)
    canvas.drawString(72, 780, "Quarterly report 2026: revenue +12%")
    canvas.drawString(72, 750, "Approved amount: $12,300")

    left, split, right = 72, 216, 360
    top, row_1, row_2, bottom = 690, 650, 610, 570
    for y in (top, row_1, row_2, bottom):
        start_x = split if y == row_1 else left
        canvas.line(start_x, y, right, y)
    for x in (left, split, right):
        canvas.line(x, bottom, x, top)

    canvas.drawString(80, 670, "Item")
    canvas.drawString(224, 670, "Value")
    canvas.drawString(224, 630, "1,245")
    canvas.drawString(224, 590, "-")
    canvas.drawString(72, 535, "End of report.")
    canvas.save()
    return stream.getvalue()


def _borderless_columns_pdf_bytes() -> bytes:
    stream = BytesIO()
    canvas = Canvas(stream, pagesize=A4)
    canvas.drawString(72, 700, "ID-01")
    canvas.drawString(300, 700, "Value 12,300")
    canvas.drawString(72, 670, "ID-02")
    canvas.drawString(300, 670, "Value 13,200")
    canvas.save()
    return stream.getvalue()


def _mixed_multipage_pdf_bytes() -> bytes:
    borderless = BytesIO()
    canvas = Canvas(borderless, pagesize=A4)
    canvas.drawString(72, 700, "ID-01")
    canvas.drawString(300, 700, "Value 12,300")
    canvas.drawString(72, 670, "ID-02")
    canvas.drawString(300, 670, "Value 13,200")
    canvas.save()
    result = PdfWriter()
    result.add_page(PdfReader(BytesIO(_grid_pdf_bytes())).pages[0])
    result.add_page(PdfReader(BytesIO(borderless.getvalue())).pages[0])
    output = BytesIO()
    result.write(output)
    return output.getvalue()


def _text_image_pdf_bytes() -> bytes:
    from reportlab.lib.utils import ImageReader

    image = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADUlEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
    )
    stream = BytesIO()
    canvas = Canvas(stream, pagesize=A4)
    canvas.drawString(72, 720, "Readable text page 1")
    canvas.drawImage(ImageReader(BytesIO(image)), 72, 650, width=24, height=24)
    canvas.showPage()
    canvas.drawImage(ImageReader(BytesIO(image)), 72, 650, width=24, height=24)
    canvas.save()
    return stream.getvalue()


def test_adapter_위장내용과_mime_확장자불일치를거부한다() -> None:
    zip_data = BytesIO()
    with ZipFile(zip_data, "w") as archive:
        archive.writestr("not-a-docx.txt", "plain text")
    adapter = PdfPlumberAdapter()
    cases = (
        (b"\x7fELF" + b"\x00" * 16, "report.txt", "text/plain"),
        (b"<!doctype html><html>", "report.pdf", "application/pdf"),
        (b"MZ" + b"\x00" * 16, "report.pdf", "application/pdf"),
        (
            zip_data.getvalue(),
            "report.docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ),
        (_grid_pdf_bytes(), "report.pdf", "text/plain"),
    )
    for data, name, media in cases:
        with pytest.raises(AppError) as error:
            adapter.extract(data, name, media)
        assert error.value.info["code"] == "EXTRACTION_FAILED"
