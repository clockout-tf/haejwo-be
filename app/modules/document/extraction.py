"""Immutable extraction metadata, separate from the public version DTO.

Locations describe the extracted document, never a PC/Drive filesystem path.
A page-only fallback is explicitly labelled; Markdown separators do not prove
that a PDF contains a table.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from io import BytesIO
from statistics import median

from app.core.exceptions import AppError, require

Row = dict[str, object]
PDF_LINE_TOLERANCE = 2.5
PDF_CELL_TOLERANCE = 0.5
PDF_PARAGRAPH_LINE_GAP = 18.0


@dataclass(frozen=True)
class ExtractedDocument:
    text: str
    blocks: list[Row]
    limitations: list[str]
    extraction_version: str = "v2"
    nested_table_headings: tuple[tuple[str, ...], ...] = ()

    def metadata(self, media: str) -> Row:
        return {"format": media, "blocks": self.blocks, "limitations": self.limitations}


def from_blocks(
    blocks: list[Row],
    limitations: tuple[str, ...] | list[str] = (),
    *,
    nested_table_headings: tuple[tuple[str, ...], ...] = (),
) -> ExtractedDocument:
    return ExtractedDocument(
        "\n".join(block["text"] for block in blocks),
        blocks,
        list(limitations),
        nested_table_headings=nested_table_headings,
    )


def txt_extract(data: bytes) -> ExtractedDocument:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise AppError("EXTRACTION_FAILED", 422, stage="extraction") from None
    if any(
        (ord(char) < 32 and char not in "\r\n\t") or 0x7F <= ord(char) <= 0x9F
        for char in text
    ):
        raise AppError("EXTRACTION_FAILED", 422, stage="extraction")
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
    nested_tables = []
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
                        nested_tables.extend(cell.tables)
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
    nested_headings = []
    while nested_tables:
        nested = nested_tables.pop()
        if not nested.rows:
            nested_headings.append(())
            continue
        nested_headings.append(
            tuple(cell.text.strip() for cell in nested.rows[0].cells)
        )
        nested_tables.extend(
            nested_table
            for row in nested.rows
            for cell in row.cells
            for nested_table in cell.tables
        )
    return from_blocks(
        blocks, limitations, nested_table_headings=tuple(nested_headings)
    )


def _pdf_page_block(page: object, page_no: int) -> Row:
    return {
        "kind": "page",
        "locator": f"page:{page_no}",
        "page": page_no,
        "text": page.extract_text() or "",
    }


def pdf_page_extract(data: bytes) -> ExtractedDocument:
    """Extract only page text when the caller requests the conservative form."""
    import pdfplumber

    with pdfplumber.open(BytesIO(data)) as pdf:
        require(not pdf.doc.encryption, "EXTRACTION_FAILED", 422)
        require(pdf.doc.is_extractable, "EXTRACTION_FAILED", 422)
        blocks = [
            _pdf_page_block(page, number) for number, page in enumerate(pdf.pages, 1)
        ]
    require(any(block["text"].strip() for block in blocks), "EXTRACTION_FAILED", 422)
    return from_blocks(
        blocks,
        ["PDF page text only: table cells and exact reading order are not certified."],
    )


def _normalized_text(text: str) -> str:
    return " ".join(text.split())


def _same_page_characters(page_text: str, structure: list[Row]) -> bool:
    """Ensure structure preserves every non-whitespace source character.

    Page text reading order is unreliable around tables, so this verifies
    coverage only; paragraph and cell positions establish their associations.
    """
    source = Counter(character for character in page_text if not character.isspace())
    extracted = Counter(
        character
        for block in structure
        for character in block["text"]
        if not character.isspace()
    )
    return source == extracted


def _ordered_text(items: list[Row]) -> str:
    lines: list[list[Row]] = []
    for item in sorted(items, key=lambda value: (value["top"], value["x0"])):
        if not lines or item["top"] - lines[-1][0] > PDF_LINE_TOLERANCE:
            lines.append([item["top"], [item]])
        else:
            lines[-1][1].append(item)
    return "".join(
        item["text"]
        for _, line in lines
        for item in sorted(line, key=lambda value: value["x0"])
    )


def _pdf_cell_span(
    box: tuple[float, float, float, float],
    x_edges: list[float],
    y_edges: list[float],
) -> tuple[int, int, int, int] | None:
    x0, top, x1, bottom = box
    indices = (
        [i for i, edge in enumerate(x_edges) if abs(edge - x0) <= PDF_CELL_TOLERANCE],
        [i for i, edge in enumerate(x_edges) if abs(edge - x1) <= PDF_CELL_TOLERANCE],
        [i for i, edge in enumerate(y_edges) if abs(edge - top) <= PDF_CELL_TOLERANCE],
        [
            i
            for i, edge in enumerate(y_edges)
            if abs(edge - bottom) <= PDF_CELL_TOLERANCE
        ],
    )
    if any(len(values) != 1 for values in indices):
        return None
    x_start, x_end, y_start, y_end = (values[0] for values in indices)
    if x_end <= x_start or y_end <= y_start:
        return None
    return y_start + 1, x_start + 1, y_end - y_start, x_end - x_start


def _pdf_table_blocks(
    table: object, page_no: int, table_no: int
) -> tuple[list[Row], list[Row]] | None:
    grid = table.extract()
    rows = table.rows
    num_rows = len(grid)
    num_cols = len(grid[0]) if grid else 0
    if (
        num_rows < 1
        or num_cols < 1
        or any(len(row) != num_cols for row in grid)
        or len(rows) != num_rows
        or any(len(row.cells) != num_cols for row in rows)
    ):
        return None

    x_edges = sorted(
        {
            round(edge, 3)
            for row in rows
            for box in row.cells
            if box is not None
            for edge in (box[0], box[2])
        }
    )
    y_edges = sorted(
        {
            round(edge, 3)
            for row in rows
            for box in row.cells
            if box is not None
            for edge in (box[1], box[3])
        }
    )
    if len(x_edges) != num_cols + 1 or len(y_edges) != num_rows + 1:
        return None

    blocks = []
    cell_boxes = []
    covered = set()
    for row_no, values in enumerate(grid, 1):
        for column_no, text in enumerate(values, 1):
            box = rows[row_no - 1].cells[column_no - 1]
            if text is None:
                if box is not None or (row_no, column_no) not in covered:
                    return None
                continue
            if not isinstance(text, str) or box is None:
                return None
            span = _pdf_cell_span(box, x_edges, y_edges)
            if span is None:
                return None
            start_row, start_column, row_span, column_span = span
            if (start_row, start_column) != (row_no, column_no):
                return None
            for row in range(row_no, row_no + row_span):
                for column in range(column_no, column_no + column_span):
                    location = (row, column)
                    if location in covered:
                        return None
                    covered.add(location)
                    if location != (row_no, column_no) and (
                        grid[row - 1][column - 1] is not None
                        or rows[row - 1].cells[column - 1] is not None
                    ):
                        return None
            locator = f"page:{page_no}/table:{table_no}/row:{row_no}/column:{column_no}"
            blocks.append(
                {
                    "kind": "cell",
                    "locator": locator,
                    "page": page_no,
                    "table": table_no,
                    "row": row_no,
                    "column": column_no,
                    "text": text,
                    "row_span": row_span,
                    "column_span": column_span,
                    "bbox": {
                        "left": box[0],
                        "top": box[1],
                        "right": box[2],
                        "bottom": box[3],
                    },
                }
            )
            cell_boxes.append(
                {
                    "page": page_no,
                    "table": table_no,
                    "row": row_no,
                    "column": column_no,
                    "text": text,
                    "bbox": box,
                }
            )
    if len(covered) != num_rows * num_cols:
        return None
    return blocks, cell_boxes


def _pdf_paragraph_blocks(
    page: object, page_no: int, tables: list[object]
) -> list[Row] | None:
    words = page.extract_words(x_tolerance=2, y_tolerance=2)
    body_words = []
    words_by_cell: dict[tuple[int, int, int], list[Row]] = {}
    cell_boxes = []
    for table_no, table in enumerate(tables, 1):
        parsed = _pdf_table_blocks(table, page_no, table_no)
        if parsed is None:
            return None
        _, current_boxes = parsed
        cell_boxes.extend(current_boxes)

    for word in words:
        x = (word["x0"] + word["x1"]) / 2
        y = (word["top"] + word["bottom"]) / 2
        table_hits = [
            table
            for table in tables
            if table.bbox[0] <= x <= table.bbox[2]
            and table.bbox[1] <= y <= table.bbox[3]
        ]
        if not table_hits:
            body_words.append(word)
            continue
        matching_cells = [
            cell
            for cell in cell_boxes
            if cell["bbox"][0] <= x <= cell["bbox"][2]
            and cell["bbox"][1] <= y <= cell["bbox"][3]
        ]
        if len(table_hits) != 1 or len(matching_cells) != 1:
            return None
        cell = matching_cells[0]
        key = (cell["page"], cell["table"], cell["row"], cell["column"])
        words_by_cell.setdefault(key, []).append(word)

    body_chars = []
    for char in page.chars:
        x = (char["x0"] + char["x1"]) / 2
        y = (char["top"] + char["bottom"]) / 2
        if not any(
            table.bbox[0] <= x <= table.bbox[2] and table.bbox[1] <= y <= table.bbox[3]
            for table in tables
        ):
            body_chars.append(char)
    source_body = "".join(_ordered_text(body_chars).split())
    extracted_body = "".join(_ordered_text(body_words).split())
    if source_body != extracted_body:
        return None

    for cell in cell_boxes:
        key = (cell["page"], cell["table"], cell["row"], cell["column"])
        positioned_words = sorted(
            words_by_cell.get(key, []), key=lambda word: (word["top"], word["x0"])
        )
        text = " ".join(word["text"] for word in positioned_words)
        if _normalized_text(text) != _normalized_text(cell["text"]):
            return None

    body_words.sort(key=lambda word: (word["top"], word["x0"]))
    lines = []
    for word in body_words:
        if not lines or abs(lines[-1][0] - word["top"]) > PDF_LINE_TOLERANCE:
            lines.append([word["top"], [word]])
        else:
            previous = lines[-1][1][-1]
            if word["x0"] - previous["x1"] > max(36, page.width * 0.08):
                return None
            lines[-1][1].append(word)

    median_height = median(word["height"] for word in body_words) if body_words else 0
    paragraph_gap = max(PDF_PARAGRAPH_LINE_GAP, median_height * 1.7)
    paragraphs = []
    current_words = []
    previous_top = None
    for top, line_words in lines:
        if previous_top is not None:
            gap = top - previous_top
            if gap > paragraph_gap:
                paragraphs.append(
                    _pdf_paragraph_block(current_words, page_no, len(paragraphs) + 1)
                )
                current_words = []
        current_words.extend(line_words)
        previous_top = top
    if current_words:
        paragraphs.append(
            _pdf_paragraph_block(current_words, page_no, len(paragraphs) + 1)
        )
    return paragraphs


def _pdf_paragraph_block(words: list[Row], page_no: int, paragraph_no: int) -> Row:
    lines = []
    for word in sorted(words, key=lambda word: (word["top"], word["x0"])):
        if not lines or abs(lines[-1][0] - word["top"]) > PDF_LINE_TOLERANCE:
            lines.append([word["top"], [word]])
        else:
            lines[-1][1].append(word)
    ordered = [word for _, line in lines for word in line]
    return {
        "kind": "paragraph",
        "locator": f"page:{page_no}/paragraph:{paragraph_no}",
        "page": page_no,
        "paragraph": paragraph_no,
        "text": " ".join(" ".join(word["text"] for word in line) for _, line in lines),
        "bbox": {
            "left": min(word["x0"] for word in ordered),
            "top": min(word["top"] for word in ordered),
            "right": max(word["x1"] for word in ordered),
            "bottom": max(word["bottom"] for word in ordered),
        },
    }


def pdfplumber_extract(data: bytes) -> ExtractedDocument:
    import pdfplumber

    with pdfplumber.open(BytesIO(data)) as pdf:
        require(not pdf.doc.encryption, "EXTRACTION_FAILED", 422)
        require(pdf.doc.is_extractable, "EXTRACTION_FAILED", 422)
        output_blocks = []
        limitations = []
        table_no = 0
        for page_no, page in enumerate(pdf.pages, 1):
            page_text = _pdf_page_block(page, page_no)
            has_images = bool(page.images)
            if has_images:
                limitations.append(
                    f"page:{page_no}: embedded image content is not extracted"
                )
                if not page_text["text"].strip():
                    output_blocks.append(page_text)
                    limitations.append(
                        f"page:{page_no}: image content is not extractable without OCR"
                    )
                    continue
            try:
                tables = page.find_tables(
                    table_settings={
                        "vertical_strategy": "lines",
                        "horizontal_strategy": "lines",
                    }
                )
            except Exception:
                output_blocks.append(page_text)
                limitations.append(
                    f"page:{page_no}: table boundaries or paragraph order could not be certified"
                )
                continue
            page_tables = []
            valid = True
            for index, table in enumerate(tables, 1):
                parsed = _pdf_table_blocks(table, page_no, table_no + index)
                if parsed is None:
                    valid = False
                    break
                table_blocks, _ = parsed
                page_tables.append((table.bbox[1], table_blocks))
            paragraph_blocks = (
                _pdf_paragraph_blocks(page, page_no, tables) if valid else None
            )
            table_no += len(tables)
            structure = list(paragraph_blocks or []) + [
                block for _, blocks in page_tables for block in blocks
            ]
            if paragraph_blocks is None or not _same_page_characters(
                page_text["text"], structure
            ):
                output_blocks.append(page_text)
                limitations.append(
                    f"page:{page_no}: table boundaries or paragraph order could not be certified"
                )
                continue
            page_items = [(block["bbox"]["top"], [block]) for block in paragraph_blocks]
            page_items.extend(page_tables)
            output_blocks.extend(
                block
                for _, group in sorted(page_items, key=lambda item: item[0])
                for block in group
            )
        require(
            any(block["text"].strip() for block in output_blocks),
            "EXTRACTION_FAILED",
            422,
        )
    return from_blocks(output_blocks, list(dict.fromkeys(limitations)))


def catalog(version: Row) -> list[Row]:
    blocks = (version.get("extraction_metadata") or {}).get("blocks")
    if version.get("extraction_version") == "v2" and isinstance(blocks, list):
        return [
            {"locator": block["locator"], "text": block["text"]}
            for block in blocks
            if block["text"].strip()
        ]
    return [{"locator": "본문", "text": version["extracted_text"]}]
