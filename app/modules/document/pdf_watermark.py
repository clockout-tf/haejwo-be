"""PDF 다운로드 사본에 사용자별 워터마크를 적용한다."""

from datetime import datetime, timezone
from io import BytesIO

from pypdf import PdfReader, PdfWriter, Transformation
from reportlab.lib.colors import Color
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas


def watermark_pdf_copy(
    content: bytes,
    user_name: str,
    downloaded_at: datetime,
    *,
    font_path: str,
) -> bytes:
    """Return a watermarked response copy without modifying the source bytes."""
    if downloaded_at.tzinfo is None or downloaded_at.utcoffset() is None:
        raise ValueError("다운로드 시각은 시간대가 지정되어야 합니다.")

    timestamp = downloaded_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    watermark = f"{user_name} · {timestamp}"
    reader = PdfReader(BytesIO(content))
    writer = PdfWriter(clone_from=reader)
    font_name = "HaejwoWatermark"
    if font_name not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont(font_name, font_path))

    for page in writer.pages:
        page.transfer_rotation_to_content()
        visible_box = page.cropbox
        left, bottom = float(visible_box.left), float(visible_box.bottom)
        width = float(visible_box.width)
        height = float(visible_box.height)
        overlay_bytes = BytesIO()
        overlay = canvas.Canvas(overlay_bytes, pagesize=(width, height))
        overlay.setFillColor(Color(0.25, 0.25, 0.25, alpha=0.42))
        overlay.setFont(font_name, 8)
        overlay.drawString(12, 10, watermark)
        overlay.save()
        overlay_bytes.seek(0)
        page.merge_transformed_page(
            PdfReader(overlay_bytes).pages[0],
            Transformation().translate(left, bottom),
        )

    result = BytesIO()
    writer.write(result)
    return result.getvalue()
