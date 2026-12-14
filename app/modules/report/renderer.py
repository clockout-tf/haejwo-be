import struct
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

from docx.document import Document as DocxDocument
from docx.table import Table as DocxTable
from docx.table import _Cell
from docx.text.paragraph import Paragraph as DocxParagraph
from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFError, TTFont
from reportlab.platypus import (
    LongTable,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    TableStyle,
)

from app.core.exceptions import require


def validate_tables(tables: list[dict]) -> None:
    for table in tables:
        width = len(table["headers"])
        require(
            1 <= width <= 12 and all(len(row) == width for row in table["rows"]),
            "INVALID_CONTENT",
            422,
            "표 머리글과 각 행의 열 수가 일치해야 합니다.",
        )


_SUBSCRIPT_TWO = "₂"


class PdfRenderer:
    def __init__(self, regular: str, bold: str) -> None:
        regular_font = self._load_font("PDF_FONT_REGULAR", "NotoSansKR", regular)
        bold_font = self._load_font("PDF_FONT_BOLD", "NotoSansKRBold", bold)
        pdfmetrics.registerFont(regular_font)
        pdfmetrics.registerFont(bold_font)

    @staticmethod
    def _load_font(setting: str, name: str, path: str) -> TTFont:
        try:
            if not Path(path).is_file():
                raise OSError
            font = TTFont(name, path)
        except OSError, TTFError, struct.error:
            raise ValueError(
                f"{setting} 설정의 글꼴 파일을 읽을 수 없습니다."
            ) from None

        for codepoint in range(0xAC00, 0xD7A4):
            if codepoint not in font.face.charWidths:
                raise ValueError(
                    f"{setting} 설정의 글꼴이 한글 음절 범위 "
                    f"U+AC00–U+D7A3을 지원하지 않습니다 "
                    f"(누락: U+{codepoint:04X})."
                )
        return font

    @staticmethod
    def paragraph(text: str, style: ParagraphStyle) -> Paragraph:
        glyphs = pdfmetrics.getFont(style.fontName).face.charWidths
        markup = []
        unsupported = []
        for character in text:
            if character in "\t\r\n" or ord(character) in glyphs:
                markup.append(escape(character))
            elif character == _SUBSCRIPT_TWO:
                markup.append("<sub>2</sub>")
            else:
                unsupported.append(character)
        require(
            not unsupported,
            "INVALID_CONTENT",
            422,
            "출력 글꼴에서 지원하지 않는 문자가 있습니다.",
        )
        return Paragraph("".join(markup).replace("\n", "<br/>"), style)

    def render(
        self,
        title: str,
        body: dict,
        author: str,
        *,
        template_document: DocxDocument | None = None,
        table_header_rows: dict[int, int] | None = None,
    ) -> bytes:
        require(bool(author.strip()), "REQUIRED_FIELDS_UNCONFIRMED", 422)
        out = BytesIO()
        normal = ParagraphStyle(
            "body", fontName="NotoSansKR", fontSize=11, leading=15, wordWrap="CJK"
        )
        heading = ParagraphStyle(
            "heading",
            parent=normal,
            fontName="NotoSansKRBold",
            fontSize=13,
            leading=18,
            spaceAfter=6,
        )
        footer_style = ParagraphStyle(
            "footer", parent=normal, fontSize=9, leading=12, alignment=TA_RIGHT
        )
        footer_text = self.paragraph(f"작성자: {author.strip()}", footer_style)
        width = A4[0] - 36 * mm
        _, footer_height = footer_text.wrap(width, A4[1])
        bottom_margin = max(22 * mm, 12 * mm + footer_height + 4 * mm)
        require(
            bottom_margin <= A4[1] / 3,
            "INVALID_CONTENT",
            422,
            "작성자 표기를 출력할 공간이 부족합니다.",
        )
        doc = SimpleDocTemplate(
            out,
            pagesize=A4,
            leftMargin=18 * mm,
            rightMargin=18 * mm,
            topMargin=18 * mm,
            bottomMargin=bottom_margin,
            title="Report",
            author="",
        )
        story = (
            self._template_story(
                template_document, width, normal, heading, table_header_rows or {}
            )
            if template_document is not None
            else [self.paragraph(title, heading), Spacer(1, 6)]
        )
        for sec in sorted(body["sections"], key=lambda s: s["order"]):
            story.append(self.paragraph(sec["title"], heading))
            if sec["text"] or template_document is None:
                story.append(self.paragraph(sec["text"], normal))
            story.append(Spacer(1, 10))
            tables = sec.get("tables", [])
            validate_tables(tables)
            for table in tables:
                cells = [[self.paragraph(cell, heading) for cell in table["headers"]]]
                cells.extend(
                    [self.paragraph(cell, normal) for cell in row]
                    for row in table["rows"]
                )
                block = LongTable(
                    cells,
                    colWidths=[(width - 12) / len(table["headers"])]
                    * len(table["headers"]),
                    repeatRows=1,
                    splitByRow=1,
                    splitInRow=1,
                )
                block.setStyle(
                    TableStyle(
                        [
                            ("GRID", (0, 0), (-1, -1), 0.4, colors.grey),
                            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eeeeee")),
                            ("VALIGN", (0, 0), (-1, -1), "TOP"),
                        ]
                    )
                )
                story.extend([block, Spacer(1, 10)])
            if sec.get("locations"):
                story.append(
                    self.paragraph("근거: " + "; ".join(sec["locations"]), normal)
                )
        for action in body.get("followups", []):
            story.append(self.paragraph(action["description"], normal))
            if "assignee_name" in action:
                story.append(
                    self.paragraph("담당자: " + action["assignee_name"], normal)
                )
            if "deadline_at" in action:
                story.append(self.paragraph("기한: " + action["deadline_at"], normal))
            if action.get("locations"):
                story.append(
                    self.paragraph("근거: " + "; ".join(action["locations"]), normal)
                )

        def footer(canvas, _doc):
            footer_text.drawOn(canvas, 18 * mm, 12 * mm)

        doc.build(story, onFirstPage=footer, onLaterPages=footer)
        return out.getvalue()

    def _template_story(
        self,
        document: DocxDocument,
        width: float,
        normal: ParagraphStyle,
        heading: ParagraphStyle,
        header_rows: dict[int, int],
    ) -> list:
        story = []
        table_number = 0
        for block in document.iter_inner_content():
            if isinstance(block, DocxParagraph):
                if block.text.strip():
                    name = block.style.name
                    style = (
                        heading
                        if name == "Title" or name.startswith("Heading")
                        else normal
                    )
                    story.extend([self.paragraph(block.text, style), Spacer(1, 6)])
            else:
                table_number += 1
                story.extend(
                    [
                        self._template_table(
                            block, width, normal, heading, header_rows.get(table_number)
                        ),
                        Spacer(1, 10),
                    ]
                )
        return story

    def _template_table(
        self,
        table: DocxTable,
        width: float,
        normal: ParagraphStyle,
        heading: ParagraphStyle,
        header_row: int | None,
    ) -> LongTable:
        weights = [column.width or 1 for column in table.columns]
        total = sum(weights)
        rows = []
        commands = [
            ("GRID", (0, 0), (-1, -1), 0.4, colors.grey),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 4),
            ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ]
        for row_number, row in enumerate(table.rows):
            values = [""] * len(weights)
            column = row.grid_cols_before
            for xml_cell in row._tr.tc_lst:
                cell = _Cell(xml_cell, table)
                is_heading = row_number == (header_row if header_row is not None else 0)
                values[column] = self.paragraph(
                    cell.text, heading if is_heading else normal
                )
                if cell.grid_span > 1:
                    commands.append(
                        (
                            "SPAN",
                            (column, row_number),
                            (column + cell.grid_span - 1, row_number),
                        )
                    )
                column += cell.grid_span
            rows.append(values)
        return LongTable(
            rows,
            colWidths=[(width - 12) * column / total for column in weights],
            repeatRows=(header_row,) if header_row is not None else 0,
            splitByRow=1,
            splitInRow=1,
            style=TableStyle(commands),
        )
