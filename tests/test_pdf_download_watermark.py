"""다운로드 PDF 사본의 사용자 워터마크를 검증한다."""

from datetime import datetime, timezone
from hashlib import sha256
from io import BytesIO
from types import SimpleNamespace

import pytest
from pypdf import PdfReader
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from app.modules.document import service as document_service
from app.modules.document.pdf_watermark import watermark_pdf_copy


def _pdf() -> bytes:
    content = BytesIO()
    document = canvas.Canvas(content, pagesize=A4)
    document.setFont("Helvetica", 12)
    for page_number in (1, 2):
        document.drawString(48, 760, f"Report body page {page_number}")
        document.showPage()
    document.save()
    return content.getvalue()


def test_모든_페이지에_사용자와_UTC_시각을표시하고_원본을보존한다(
    validate_pdf_test_fonts,
):
    regular_font, _ = validate_pdf_test_fonts
    source = _pdf()
    original_digest = sha256(source).hexdigest()
    timestamp = datetime(2026, 12, 19, 3, 5, tzinfo=timezone.utc)

    first = watermark_pdf_copy(source, "사용자 A", timestamp, font_path=regular_font)
    second = watermark_pdf_copy(
        source, "사용자 B", timestamp.replace(minute=6), font_path=regular_font
    )

    assert sha256(source).hexdigest() == original_digest
    assert first != source
    first_pages = PdfReader(BytesIO(first)).pages
    second_pages = PdfReader(BytesIO(second)).pages
    assert len(first_pages) == len(second_pages) == 2
    for page_number, (first_page, second_page) in enumerate(
        zip(first_pages, second_pages, strict=True), start=1
    ):
        first_text = first_page.extract_text()
        second_text = second_page.extract_text()
        assert f"Report body page {page_number}" in first_text
        assert "사용자 A · 2026-12-19 03:05 UTC" in first_text
        assert "사용자 B · 2026-12-19 03:06 UTC" in second_text


def test_시간대없는_다운로드시각은_거부한다(validate_pdf_test_fonts):
    regular_font, _ = validate_pdf_test_fonts
    with pytest.raises(ValueError, match="시간대"):
        watermark_pdf_copy(
            b"invalid pdf",
            "사용자 A",
            datetime(2026, 12, 19),
            font_path=regular_font,
        )


def test_다운로드_응답에만_사용자_워터마크를_적용한다(
    monkeypatch, validate_pdf_test_fonts
):
    regular_font, _ = validate_pdf_test_fonts
    source = _pdf()
    original_digest = sha256(source).hexdigest()
    ref = {"id": "pdf-ref", "filename": "report.pdf", "media_type": "application/pdf"}

    def authorized_file_access(u, actor, file_ref_id, *, allow_pc_output=False):
        assert actor == "download-user"
        assert file_ref_id == ref["id"]
        return ref

    monkeypatch.setattr(document_service, "file_access", authorized_file_access)
    monkeypatch.setattr(document_service, "read_ref", lambda *args, **kwargs: source)
    u = SimpleNamespace(get=lambda table, user_id: {"display_name": "다운로드 사용자"})
    app = SimpleNamespace(
        storage=object(),
        config=SimpleNamespace(
            app_env="test", use_test_adapters=True, pdf_font_regular=regular_font
        ),
    )

    response = document_service.download(
        u, "download-user", {}, {"file_ref_id": ref["id"]}, {}, app, verified={}
    )

    pages = PdfReader(BytesIO(response.body)).pages
    assert response.media_type == "application/octet-stream"
    assert sha256(source).hexdigest() == original_digest
    assert len(pages) == 2
    assert all("다운로드 사용자 · " in page.extract_text() for page in pages)
