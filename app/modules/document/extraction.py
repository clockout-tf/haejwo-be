"""Immutable extraction metadata, separate from the public version DTO.

Locations describe the extracted document, never a PC/Drive filesystem path.
A page-only fallback is explicitly labelled; Markdown separators do not prove
that a PDF contains a table.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from io import BytesIO

from app.core.exceptions import require

Row = dict[str, object]


@dataclass(frozen=True)
class ExtractedDocument:
    text: str
    blocks: list[Row]
    limitations: list[str]
    extraction_version: str = "v2"

    def metadata(self, media: str) -> Row:
        return {"format": media, "blocks": self.blocks, "limitations": self.limitations}


def from_blocks(
    blocks: list[Row], limitations: tuple[str, ...] | list[str] = ()
) -> ExtractedDocument:
    return ExtractedDocument(
        "\n".join(block["text"] for block in blocks), blocks, list(limitations)
    )


def txt_extract(data: bytes) -> ExtractedDocument:
    text = data.decode("utf-8-sig")
    # Preserve punctuation, whitespace and empty lines in the extracted text.
    blocks = [
        {"kind": "paragraph", "locator": f"paragraph:{i}", "paragraph": i, "text": line}
        for i, line in enumerate(text.splitlines(), 1)
    ]
    return ExtractedDocument(text, blocks, [])


def docx_extract(data: bytes) -> ExtractedDocument:
    from docx import Document
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    doc = Document(BytesIO(data))
    blocks = []
    paragraph_no = table_no = 0
    limitations = []
    for element in doc.iter_inner_content():
        if isinstance(element, Paragraph):
            paragraph_no += 1
            blocks.append(
                {
                    "kind": "paragraph",
                    "locator": f"paragraph:{paragraph_no}",
                    "paragraph": paragraph_no,
                    "text": element.text,
                }
            )
        elif isinstance(element, Table):
            table_no += 1
            seen = {}
            for row_no, row in enumerate(element.rows, 1):
                for col_no, cell in enumerate(row.cells, row.grid_cols_before + 1):
                    if cell._tc in seen:
                        previous = seen[cell._tc]
                        previous["row_span"] = max(
                            previous["row_span"], row_no - previous["row"] + 1
                        )
                        previous["column_span"] = max(
                            previous["column_span"], col_no - previous["column"] + 1
                        )
                        continue
                    locator = f"table:{table_no}/row:{row_no}/column:{col_no}"
                    # Table nesting is not flattened into invented
                    # outer-cell coordinates.
                    if cell.tables:
                        limitations.append(
                            f"{locator}: nested table structure unavailable"
                        )
                    block = {
                        "kind": "cell",
                        "locator": locator,
                        "table": table_no,
                        "row": row_no,
                        "column": col_no,
                        "text": cell.text,
                        "row_span": 1,
                        "column_span": 1,
                    }
                    seen[cell._tc] = block
                    blocks.append(block)
    return from_blocks(blocks, limitations)


def pdf_page_extract(data: bytes) -> ExtractedDocument:
    from pypdf import PdfReader

    pdf = PdfReader(BytesIO(data))
    require(not pdf.is_encrypted, "EXTRACTION_FAILED", 422)
    blocks = [
        {
            "kind": "page",
            "locator": f"page:{i}",
            "page": i,
            "text": page.extract_text() or "",
        }
        for i, page in enumerate(pdf.pages, 1)
    ]
    require(any(block["text"].strip() for block in blocks), "EXTRACTION_FAILED", 422)
    return from_blocks(
        blocks,
        ["PDF page text only: table cells and exact reading order are not certified."],
    )


def pdf_docling_extract(
    document: object, fallback: ExtractedDocument
) -> ExtractedDocument:
    """Use Docling's actual item provenance and cell grid, not text heuristics."""
    blocks = []
    table_no = paragraph_no = 0
    limitations = []
    extracted_by_page: dict[int, list[str]] = {}
    fallback_by_page = {
        block["page"]: block["text"]
        for block in fallback.blocks
        if block["text"].strip()
    }
    for item, _ in document.iterate_items():
        pages = {
            p.page_no
            for p in (getattr(item, "prov", None) or [])
            if getattr(p, "page_no", None)
        }
        if len(pages) != 1:
            # Do not invent one page for a multi-page / unlocated item.
            return fallback
        page = next(iter(pages))
        if page not in {block["page"] for block in fallback.blocks}:
            return fallback
        table_data = getattr(item, "data", None)
        cells = getattr(table_data, "table_cells", None)
        if cells is not None:
            if not cells:
                return fallback
            num_rows = getattr(table_data, "num_rows", None)
            num_cols = getattr(table_data, "num_cols", None)
            if (
                type(num_rows) is not int
                or type(num_cols) is not int
                or num_rows < 1
                or num_cols < 1
            ):
                return fallback
            table_no += 1
            occupied = []
            for cell in cells:
                start_row = getattr(cell, "start_row_offset_idx", None)
                start_col = getattr(cell, "start_col_offset_idx", None)
                cell_text = getattr(cell, "text", None)
                if (
                    type(start_row) is not int
                    or type(start_col) is not int
                    or not isinstance(cell_text, str)
                ):
                    return fallback
                row, col = start_row + 1, start_col + 1
                end_row = getattr(cell, "end_row_offset_idx", None)
                end_col = getattr(cell, "end_col_offset_idx", None)
                if (end_row is not None and type(end_row) is not int) or (
                    end_col is not None and type(end_col) is not int
                ):
                    return fallback
                row_span = getattr(
                    cell,
                    "row_span",
                    (end_row if end_row is not None else start_row) - start_row,
                )
                column_span = getattr(
                    cell,
                    "col_span",
                    (end_col if end_col is not None else start_col) - start_col,
                )
                if type(row_span) is not int or type(column_span) is not int:
                    return fallback
                if min(row, col, row_span, column_span) < 1:
                    return fallback
                row_end = row + row_span - 1
                col_end = col + column_span - 1
                if row_end > num_rows or col_end > num_cols:
                    return fallback
                if (
                    end_row is not None
                    and cell.end_row_offset_idx - start_row != row_span
                ) or (
                    end_col is not None
                    and cell.end_col_offset_idx - start_col != column_span
                ):
                    return fallback
                if any(
                    row <= other_row_end
                    and row_end >= other_row
                    and col <= other_col_end
                    and col_end >= other_col
                    for other_row, other_col, other_row_end, other_col_end in occupied
                ):
                    return fallback
                occupied.append((row, col, row_end, col_end))
                locator = f"page:{page}/table:{table_no}/row:{row}/column:{col}"
                blocks.append(
                    {
                        "kind": "cell",
                        "locator": locator,
                        "page": page,
                        "table": table_no,
                        "row": row,
                        "column": col,
                        "text": cell_text,
                        "row_span": row_span,
                        "column_span": column_span,
                    }
                )
                extracted_by_page.setdefault(page, []).append(cell_text)
        elif isinstance(getattr(item, "text", None), str):
            paragraph_no += 1
            blocks.append(
                {
                    "kind": "paragraph",
                    "locator": f"page:{page}/paragraph:{paragraph_no}",
                    "page": page,
                    "paragraph": paragraph_no,
                    "text": item.text,
                }
            )
            extracted_by_page.setdefault(page, []).append(item.text)
        else:
            limitations.append(f"page:{page}: unsupported non-text item")
    if not blocks or not any(b["text"].strip() for b in blocks):
        return fallback
    if not fallback_by_page.keys() <= extracted_by_page.keys():
        return fallback
    for page, page_text in fallback_by_page.items():
        extracted_text = "".join(extracted_by_page[page])
        missing_characters = Counter(c for c in page_text if not c.isspace()) - Counter(
            c for c in extracted_text if not c.isspace()
        )
        if missing_characters:
            return fallback
    return from_blocks(blocks, limitations)


def catalog(version: Row) -> list[Row]:
    blocks = (version.get("extraction_metadata") or {}).get("blocks")
    if version.get("extraction_version") == "v2" and isinstance(blocks, list):
        return [
            {"locator": block["locator"], "text": block["text"]}
            for block in blocks
            if block["text"].strip()
        ]
    return [{"locator": "본문", "text": version["extracted_text"]}]
