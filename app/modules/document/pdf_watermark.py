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
    recipient_copy: bool = False,
) -> bytes:
    """원본을 변경하지 않고 사용자 워터마크가 적용된 응답용 사본을 반환한다."""
    if downloaded_at.tzinfo is None or downloaded_at.utcoffset() is None:
        raise ValueError("다운로드 시각은 시간대가 지정되어야 합니다.")

    timestamp = downloaded_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    watermark = (
        f"수신자 · {user_name}" if recipient_copy else f"{user_name} · {timestamp}"
    )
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
        margin = 6
        available_width = width - 2 * margin
        if available_width <= 0:
            raise ValueError("PDF 표시 영역이 워터마크를 담기에 너무 좁습니다.")

        font_size = 8
        while (
            pdfmetrics.stringWidth(watermark, font_name, font_size) > available_width
            and font_size > 6
        ):
            font_size -= 0.5
        lines = []
        line = ""
        for character in watermark:
            candidate = line + character
            if (
                line
                and pdfmetrics.stringWidth(candidate, font_name, font_size)
                > available_width
            ):
                lines.append(line)
                line = character
            else:
                line = candidate
        if line:
            lines.append(line)
        leading = max(8, font_size * 1.25)
        if len(lines) * leading + 2 * margin > height:
            raise ValueError("PDF 표시 영역이 워터마크를 담기에 너무 낮습니다.")

        overlay_bytes = BytesIO()
        overlay = canvas.Canvas(overlay_bytes, pagesize=(width, height))
        overlay.setFillColor(Color(0.25, 0.25, 0.25, alpha=0.42))
        overlay.setFont(font_name, font_size)
        for line_number, line in enumerate(lines):
            # 이후 다운로드 시 상단에 추가되는 사용자명과 겹치지 않게 분리한다.
            y = (
                margin + leading * (len(lines) - line_number - 1)
                if recipient_copy
                else height - margin - leading * (line_number + 1)
            )
            overlay.drawString(margin, y, line)
        overlay.save()
        overlay_bytes.seek(0)
        page.merge_transformed_page(
            PdfReader(overlay_bytes).pages[0],
            Transformation().translate(left, bottom),
        )

    result = BytesIO()
    writer.write(result)
    return result.getvalue()
