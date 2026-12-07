"""문서 추출의 구조와 원문 위치를 검증한다."""

import base64
from io import BytesIO
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from docx import Document
from pypdf import PdfReader, PdfWriter
from reportlab.lib.pagesizes import A4
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

from app.core.contracts import SCHEMAS, validate
from app.core.exceptions import AppError
from app.modules.document.extraction import (
    _pdf_table_blocks,
    catalog,
    docx_extract,
    pdf_page_extract,
    pdfplumber_extract,
    txt_extract,
)
from app.platform.document_extraction import PdfPlumberAdapter
from tests.fixtures.pdf_fonts import nanum_font_paths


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
    font_path, _ = nanum_font_paths()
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


def test_txt_문단순서와문자및원문위치를보존한다() -> None:
    result = txt_extract("첫 줄 2026년 #1\n둘째 줄: 완료!\n".encode())

    assert result.text == "첫 줄 2026년 #1\n둘째 줄: 완료!\n"
    assert [block["locator"] for block in result.blocks] == [
        "paragraph:1",
        "paragraph:2",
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


def test_txt_줄바꿈과탭은허용하고_바이너리제어문자는거부한다() -> None:
    assert txt_extract(b"one\r\ntwo\tthree").text == "one\r\ntwo\tthree"
    for data in (b"a\x00b", b"a\x01b", b"a\x7fb", b"a\xc2\x85b"):
        with pytest.raises(AppError) as error:
            txt_extract(data)
        assert error.value.info["code"] == "EXTRACTION_FAILED"


@pytest.mark.parametrize(
    "schema_name,field",
    [("InputSelection", "client_filename"), ("UploadInput", "filename")],
)
def test_파일명은_제어문자를거부하고_한글파일명을허용한다(schema_name, field):
    schema = SCHEMAS[schema_name]["properties"][field]
    validate(schema, "보고서 (최종).pdf")
    for name in ("a.txt\x00.pdf", "a.txt\r\nBcc:evil"):
        with pytest.raises(AppError) as error:
            validate(schema, name)
        assert error.value.info["code"] == "VALIDATION_ERROR"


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


def test_adapter는_mime_대소문자와_매개변수를정규화한다() -> None:
    adapter = PdfPlumberAdapter()
    cases = (
        (_grid_pdf_bytes(), "report.pdf", " APPLICATION/PDF ; charset=binary"),
        (
            _docx_bytes(),
            "report.docx",
            "APPLICATION/VND.OPENXMLFORMATS-OFFICEDOCUMENT.WORDPROCESSINGML.DOCUMENT; charset=binary",
        ),
        (b"valid\ntext", "report.txt", "TEXT/PLAIN; charset=UTF-8"),
    )

    for data, name, media in cases:
        result = adapter.extract(data, name, media)
        assert result.text


def test_pdf_adapter_페이지전용모드는_시그니처를검사한뒤_페이지추출한다() -> None:
    result = PdfPlumberAdapter().extract(
        _grid_pdf_bytes(), "report.pdf", "application/pdf", page_only=True
    )
    assert result.blocks[0]["kind"] == "page"


def test_adapter는_octet_stream_mime_호환을유지한다() -> None:
    result = PdfPlumberAdapter().extract(
        b"valid\ntext", "report.txt", "application/octet-stream"
    )
    assert result.text == "valid\ntext"


def test_docx_문단표좌표와병합셀을보존한다() -> None:
    result = docx_extract(_docx_bytes())

    assert [
        block["text"] for block in result.blocks if block["kind"] == "paragraph"
    ] == [
        "첫 문단: 보고서 2026년 11월!",
        "마지막 문단 (완료).",
    ]
    cells = [block for block in result.blocks if block["kind"] == "cell"]
    assert [(cell["row"], cell["column"], cell["text"]) for cell in cells] == [
        (1, 1, "항목 #1"),
        (1, 2, "금액 ₩12,300"),
        (2, 1, "병합 셀"),
    ]
    assert cells[-1]["column_span"] == 2
    assert cells[-1]["locator"] == "table:1/row:2/column:1"


def test_pdfplumber_표셀병합빈칸숫자와원문좌표를검증한다() -> None:
    result = pdfplumber_extract(_grid_pdf_bytes())

    paragraphs = [block for block in result.blocks if block["kind"] == "paragraph"]
    assert [block["text"] for block in paragraphs] == [
        "Quarterly report 2026: revenue +12%",
        "Approved amount: $12,300",
        "End of report.",
    ]
    cells = [block for block in result.blocks if block["kind"] == "cell"]
    assert [(cell["row"], cell["column"], cell["text"]) for cell in cells] == [
        (1, 1, "Item"),
        (1, 2, "Value"),
        (2, 2, "1,245"),
        (3, 1, ""),
        (3, 2, "-"),
    ]
    assert cells[0]["row_span"] == 2
    assert cells[0]["column_span"] == 1
    assert cells[3]["bbox"]["left"] < cells[3]["bbox"]["right"]
    assert result.limitations == []


def test_pdfplumber_경계없는열은페이지단위fallback한다() -> None:
    result = PdfPlumberAdapter().extract(
        _borderless_columns_pdf_bytes(), "columns.pdf", "application/pdf"
    )

    assert len(result.blocks) == 1
    assert result.blocks[0]["kind"] == "page"
    assert "ID-01" in result.text and "ID-02" in result.text
    assert result.limitations == [
        "page:1: table boundaries or paragraph order could not be certified"
    ]


def test_pdfplumber_텍스트이미지혼합에서이미지내용제한을표시한다() -> None:
    result = PdfPlumberAdapter().extract(
        _text_image_pdf_bytes(), "mixed-image.pdf", "application/pdf"
    )

    assert "Readable text page 1" in result.text
    assert any(
        block["kind"] == "page" and block["page"] == 2 for block in result.blocks
    )
    assert "page:1: embedded image content is not extracted" in result.limitations
    assert "page:2: image content is not extractable without OCR" in result.limitations


def test_pdfplumber_불확실한페이지에서다른페이지구조를유지한다() -> None:
    result = pdfplumber_extract(_mixed_multipage_pdf_bytes())

    assert any(
        block["kind"] == "cell" and block["page"] == 1 for block in result.blocks
    )
    assert any(
        block["kind"] == "page" and block["page"] == 2 for block in result.blocks
    )
    assert "ID-02" in result.text
    assert result.limitations == [
        "page:2: table boundaries or paragraph order could not be certified"
    ]


def test_pdfplumber_한글기호숫자를보존한다() -> None:
    result = PdfPlumberAdapter().extract(
        _korean_pdf_bytes(), "korean.pdf", "application/pdf"
    )

    assert "한글 문서 2026년 ₩12,300 · #완료!" in result.text
    assert result.blocks[0]["kind"] == "paragraph"


@pytest.mark.parametrize("mutation", ["changed", "missing", "duplicate"])
def test_pdfplumber_본문단어누락중복변조시페이지fallback한다(
    monkeypatch: pytest.MonkeyPatch, mutation: str
) -> None:
    import pdfplumber

    original = pdfplumber.page.Page.extract_words
    changed = False

    def mutate_words(page: object, *args: object, **kwargs: object) -> list[dict]:
        nonlocal changed
        words = original(page, *args, **kwargs)
        if getattr(page, "page_number") != 1:
            return words
        target = next(word for word in words if "12,300" in word["text"])
        if mutation == "changed":
            target["text"] = target["text"].replace("12,300", "13,200")
        elif mutation == "missing":
            words.remove(target)
        else:
            words.append(target.copy())
        changed = True
        return words

    monkeypatch.setattr(pdfplumber.page.Page, "extract_words", mutate_words)
    result = PdfPlumberAdapter().extract(
        _grid_pdf_bytes(), "report.pdf", "application/pdf"
    )

    assert changed
    assert len(result.blocks) == 1
    assert result.blocks[0]["kind"] == "page"
    assert "12,300" in result.blocks[0]["text"]
    assert (
        "page:1: table boundaries or paragraph order could not be certified"
        in result.limitations
    )


def test_pdf_페이지결과는구조불확실성을표시한다() -> None:
    result = pdf_page_extract(_grid_pdf_bytes())

    assert result.blocks[0]["kind"] == "page"
    assert result.blocks[0]["locator"] == "page:1"
    assert result.limitations == [
        "PDF page text only: table cells and exact reading order are not certified."
    ]


def test_pdf_암호화손상빈본문은실패한다() -> None:
    writer = PdfWriter()
    writer.append(PdfReader(BytesIO(_grid_pdf_bytes())))
    writer.encrypt("test-password")
    encrypted = BytesIO()
    writer.write(encrypted)

    adapter = PdfPlumberAdapter()
    for data in (encrypted.getvalue(), b"not a pdf", _grid_pdf_bytes()[:100]):
        with pytest.raises(AppError) as error:
            adapter.extract(data, "source.pdf", "application/pdf")
        assert error.value.info["code"] == "EXTRACTION_FAILED"

    empty_password_writer = PdfWriter()
    empty_password_writer.append(PdfReader(BytesIO(_grid_pdf_bytes())))
    empty_password_writer.encrypt("")
    empty_password_pdf = BytesIO()
    empty_password_writer.write(empty_password_pdf)
    with pytest.raises(AppError) as error:
        PdfPlumberAdapter().extract(
            empty_password_pdf.getvalue(), "empty-password.pdf", "application/pdf"
        )
    assert error.value.info["code"] == "EXTRACTION_FAILED"
    with pytest.raises(AppError) as error:
        pdf_page_extract(empty_password_pdf.getvalue())
    assert error.value.info["code"] == "EXTRACTION_FAILED"

    with pytest.raises(AppError) as error:
        adapter.extract(_grid_pdf_bytes()[:0], "empty.pdf", "application/pdf")
    assert error.value.info["code"] == "EXTRACTION_FAILED"


def test_지원하지않는형식과손상된docx는실패한다() -> None:
    adapter = PdfPlumberAdapter()
    for data, name, code in (
        (b"x", "source.csv", "UNSUPPORTED_FORMAT"),
        (b"broken", "source.docx", "EXTRACTION_FAILED"),
    ):
        with pytest.raises(AppError) as error:
            adapter.extract(data, name, "application/octet-stream")
        assert error.value.info["code"] == code


def test_pdfplumber_겹친그리드와잘못된span은구조로받지않는다() -> None:
    table = SimpleNamespace(
        extract=lambda: [["A", "B"], ["C", "D"]],
        rows=[
            SimpleNamespace(cells=[(10, 10, 50, 30), (10, 10, 50, 30)]),
            SimpleNamespace(cells=[(10, 30, 30, 50), (30, 30, 50, 50)]),
        ],
    )

    assert _pdf_table_blocks(table, 1, 1) is None
