"""Immutable extraction metadata, separate from the public version DTO.

Locations describe the extracted document, never a PC/Drive filesystem path.
A page-only fallback is explicitly labelled; Markdown separators do not prove
that a PDF contains a table.
"""

from __future__ import annotations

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
            table_no += 1
            seen = set()
            for cell in cells:
                start_row = cell.start_row_offset_idx
                start_col = cell.start_col_offset_idx
                row, col = start_row + 1, start_col + 1
                row_span = getattr(
                    cell,
                    "row_span",
                    getattr(cell, "end_row_offset_idx", start_row) - start_row,
                )
                column_span = getattr(
                    cell,
                    "col_span",
                    getattr(cell, "end_col_offset_idx", start_col) - start_col,
                )
                if min(row, col, row_span, column_span) < 1:
                    return fallback
                locator = f"page:{page}/table:{table_no}/row:{row}/column:{col}"
                if locator in seen:
                    return fallback
                seen.add(locator)
                blocks.append(
                    {
                        "kind": "cell",
                        "locator": locator,
                        "page": page,
                        "table": table_no,
                        "row": row,
                        "column": col,
                        "text": cell.text,
                        "row_span": row_span,
                        "column_span": column_span,
                    }
                )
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
        else:
            limitations.append(f"page:{page}: unsupported non-text item")
    if not blocks or not any(b["text"].strip() for b in blocks):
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
