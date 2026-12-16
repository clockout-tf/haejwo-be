"""반복 머리말·바닥글과 실제 전체 쪽수를 포함한 PDF 페이지 장식."""

from reportlab.lib.colors import HexColor
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen.canvas import Canvas

from app.core.exceptions import require
from app.modules.report.flow_pdf_text import inline_paragraph, paragraph
from app.modules.report.renderer import PdfRenderer


class CountingCanvas(Canvas):
    """완성된 페이지 상태에 실제 총 쪽수를 기록한 뒤 한 번만 직렬화한다."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._page_states = []
        self._number_placement = None

    def showPage(self) -> None:
        self._page_states.append(dict(self.__dict__))
        self._startPage()

    def save(self) -> None:
        total = len(self._page_states)
        for state in self._page_states:
            self.__dict__.update(state)
            if self._number_placement:
                x, y, mode, color, font_size, font_name = self._number_placement
                page = self.getPageNumber()
                text = f"{page:02}"
                if mode in {"page_total", "padded_page_total"}:
                    text += f" / {total:02}"
                self.setFont(font_name, font_size)
                self.setFillColor(HexColor(color))
                self.drawRightString(x, y, text)
            super().showPage()
        super().save()


class PageDecorations:
    def __init__(
        self,
        renderer: PdfRenderer,
        page: dict,
        profile: dict,
        paper: tuple,
        left: float,
        right: float,
        top: float,
        bottom: float,
        header: str,
        footer_blocks: list[dict],
    ) -> None:
        self.renderer, self.page, self.profile = renderer, page, profile
        self.paper, self.left, self.top = paper, left, top
        self.width = paper[0] - left - right
        self.header = header
        self.accent = profile.get("theme", {}).get("accent", "#202124")
        self.normal = {
            "font_size_pt": 8,
            "foreground": profile.get("theme", {}).get("muted", "#455369"),
        }
        self.footer_style = {**self.normal, **profile.get("footer_style", {})}
        self.footer_style["text_align"] = "left"
        self.number_style = {
            "font_size_pt": self.footer_style["font_size_pt"],
            "foreground": self.footer_style["foreground"],
            "bold": False,
            **profile.get("page_number_style", {}),
        }
        self.number_font = (
            "NotoSansKRBold" if self.number_style["bold"] else "NotoSansKR"
        )
        # Reserve six digits for long documents; never draw a number
        # on top of a right-aligned source label or wrapped source filename.
        self.number_format = profile.get("page_number_format", "padded_page")
        number_sample = (
            "999999 / 999999"
            if self.number_format in {"page_total", "padded_page_total"}
            else "999999"
        )
        reserve = (
            stringWidth(
                number_sample, self.number_font, self.number_style["font_size_pt"]
            )
            + 10
            if page["page_numbers"]
            else 0
        )
        padding = self.footer_style.get("padding_pt", 0)
        self.footer_width = self.width - reserve - 2 * padding
        require(self.footer_width >= 32, "INVALID_CONTENT", 422)
        self.footer = (
            inline_paragraph(renderer, footer_blocks, self.footer_style)
            if footer_blocks
            else paragraph(
                renderer, profile.get("footer_text", page["footer"]), self.footer_style
            )
        )
        _, self.footer_height = self.footer.wrap(self.footer_width, 1_000_000)
        if page["page_numbers"] and "page_number_style" in profile:
            self.footer_height = max(
                self.footer_height, self.number_style["font_size_pt"]
            )
        self.footer_y = max(8, bottom * 0.25)
        self.rule_y = self.footer_y + self.footer_height + 5
        self.body_bottom = max(bottom, self.rule_y + 8)
        self._header_layouts = {}

    def _rule(self, canvas: Canvas, style: dict, y: float) -> None:
        if style.get("border_style", "solid") == "none":
            return
        canvas.setStrokeColor(HexColor(style.get("border_color", self.accent)))
        canvas.setLineWidth(style.get("border_width_pt", 0.6))
        canvas.setDash(
            *{"dashed": (3, 2), "dotted": (1, 2)}.get(style.get("border_style"), ())
        )
        canvas.line(self.left, y, self.left + self.width, y)
        canvas.setDash()

    def _header_layout(self, descriptor: str, header_text: str | None = None):
        effective_header = self.header if header_text is None else header_text
        cache_key = (effective_header, descriptor)
        if cache_key in self._header_layouts:
            return self._header_layouts[cache_key]
        style = self.profile.get("header_style", {})
        content_left = self.left + style.get("padding_pt", 0)
        width = self.width - 2 * style.get("padding_pt", 0)
        parts = []

        def add_part(text, part_style, x, available):
            require(
                available > 0,
                "INVALID_CONTENT",
                422,
                "머리글을 표시할 폭이 부족합니다.",
            )
            item = paragraph(self.renderer, text, part_style)
            _, height = item.wrap(available, 1_000_000)
            parts.append((item, x, height))

        if descriptor:
            right_style = {
                **self.normal,
                **self.profile.get("header_right_style", {}),
                "text_align": "right",
            }
            # Both sides can wrap within independent halves without crossing.
            add_part(
                descriptor, right_style, content_left + width / 2 + 6, width / 2 - 6
            )
            width = width / 2 - 6
        text = effective_header
        brand, separator, tail = text.partition("   ")
        if (
            separator
            and (not style or "header_brand_style" in self.profile)
            and not descriptor
        ):
            brand_style = {
                "font_size_pt": 11,
                "foreground": self.accent,
                "bold": True,
                **self.profile.get("header_brand_style", {}),
            }
            brand_font = "NotoSansKRBold" if brand_style.get("bold") else "NotoSansKR"
            brand_width = stringWidth(brand, brand_font, brand_style["font_size_pt"])
            tail_width = stringWidth(tail, "NotoSansKR", 8)
            if brand_width + 6 >= width:
                item = inline_paragraph(
                    self.renderer,
                    [
                        {"text": brand + "   ", "style": brand_style},
                        {"text": tail, "style": {**self.normal, **style}},
                    ],
                    {**self.normal, **style},
                )
                _, height = item.wrap(width, 1_000_000)
                parts.append((item, content_left, height))
                text = ""
            else:
                alignment = self.profile.get("header_align", "left")
                remaining = max(0, width - brand_width - 6 - tail_width)
                content_left += {"right": remaining, "center": remaining / 2}.get(
                    alignment, 0
                )
                add_part(brand, brand_style, content_left, width)
                content_left += brand_width + 6
                width -= brand_width + 6
                text = tail
        if text:
            label_style = {**self.normal, **style}
            label_style.setdefault(
                "text_align", self.profile.get("header_align", "left")
            )
            add_part(text, label_style, content_left, width)
        wrapped_shift = max(
            (height - item.style.leading for item, _, height in parts), default=0
        )
        top_clearance = 2 if style.get("background") else 0
        available_above = self.top - 12 - top_clearance
        page_shift = max(
            (height - available_above for _, _, height in parts), default=0
        )
        shift = max(wrapped_shift, page_shift)
        result = (parts, max(0, shift))
        self._header_layouts[cache_key] = result
        return result

    def header_shift(self, descriptor: str, header_text: str | None = None) -> float:
        return self._header_layout(descriptor, header_text)[1]

    def _header(
        self, canvas: Canvas, descriptor: str, header_text: str | None = None
    ) -> None:
        style = self.profile.get("header_style", {})
        parts, shift = self._header_layout(descriptor, header_text)
        y = self.paper[1] - self.top + 12 - shift
        if background := style.get("background"):
            canvas.setFillColor(HexColor(background))
            old_height = style.get("font_size_pt", 8) * style.get("line_height", 1.35)
            background_height = (
                max((height for _, _, height in parts), default=old_height)
                if shift
                else old_height
            )
            canvas.rect(
                self.left, y - 2, self.width, background_height + 4, stroke=0, fill=1
            )
        for item, x, _ in parts:
            item.drawOn(canvas, x, y)
        self._rule(canvas, style, self.paper[1] - self.top + 9 - shift)

    def callback(self, descriptor: str, header_text: str | None = None):
        def decorate(canvas, _pdf):
            canvas.saveState()
            if band := self.profile.get("theme", {}).get("accent_band_height_pt"):
                canvas.setFillColor(HexColor(self.accent))
                canvas.rect(
                    0, self.paper[1] - band, self.paper[0], band, stroke=0, fill=1
                )
            self._header(canvas, descriptor, header_text)
            if background := self.footer_style.get("background"):
                canvas.setFillColor(HexColor(background))
                canvas.rect(
                    self.left,
                    self.footer_y - 2,
                    self.width,
                    self.footer_height + 4,
                    stroke=0,
                    fill=1,
                )
            self.footer.drawOn(
                canvas,
                self.left + self.footer_style.get("padding_pt", 0),
                self.footer_y,
            )
            self._rule(
                canvas, {**self.footer_style, "border_style": "solid"}, self.rule_y
            )
            canvas._number_placement = (
                (
                    self.left + self.width,
                    self.footer_y
                    + self.footer_height
                    - self.number_style["font_size_pt"],
                    self.number_format,
                    self.number_style["foreground"],
                    self.number_style["font_size_pt"],
                    self.number_font,
                )
                if self.page["page_numbers"]
                else None
            )
            canvas.restoreState()

        return decorate
