"""Read and fill the supported body paragraphs and tables of a DOCX template."""

from copy import deepcopy
from io import BytesIO
from typing import Annotated, Literal
from zipfile import BadZipFile

from docx import Document
from docx.document import Document as DocxDocument
from docx.opc.exceptions import PackageNotFoundError
from docx.table import Table, _Cell, _Row
from lxml.etree import XMLSyntaxError
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.exceptions import AppError, require
from app.core.template_payload import DOCX_MAPPING as DOCX_MAPPING

Position = Annotated[int, Field(gt=0)]


class CellBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    source: Literal[
        "section",
        "author",
        "title",
        "created_date",
        "period_start",
        "period_end",
        "period",
    ]
    section_id: str | None = None
    table: Position
    row: Position
    column: Position


class ExpenseTotals(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    supply_column: Position
    tax_column: Position
    amount_column: Position
    total_row: Position


class RepeatedRows(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    section_id: str | None = None
    from_followups: bool = False
    source_table: Position = 1
    table: Position
    first_row: Position
    last_row: Position
    headers: list[str] = Field(min_length=1, max_length=12)
    expense_totals: ExpenseTotals | None = None


class DocxMapping(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    fields: list[CellBinding] = Field(max_length=300)
    repeats: list[RepeatedRows] = Field(max_length=100)
    approval_table: Position | None = None


def open_docx(data: bytes) -> DocxDocument:
    try:
        return Document(BytesIO(data))
    except BadZipFile, KeyError, PackageNotFoundError, ValueError, XMLSyntaxError:
        raise AppError(
            "INVALID_CONTENT", 422, "DOCX 양식 원본을 읽을 수 없습니다."
        ) from None


def _mapping_required(valid: bool) -> None:
    require(valid, "VALIDATION_ERROR", 422, "DOCX 양식의 필드·표 매핑을 확인하세요.")


def template_cell(table: Table, row: int, column: int) -> _Cell:
    _mapping_required(1 <= row <= len(table.rows))
    cells = table.rows[row - 1].cells
    _mapping_required(1 <= column <= len(cells))
    _mapping_required(not table.rows[row - 1].grid_cols_before)
    cell = cells[column - 1]
    _mapping_required(cell.grid_span == 1 and cell._tc.vMerge is None)
    return cell


def parse_mapping(
    document: DocxDocument, value: object, section_ids: set[str]
) -> DocxMapping:
    """Check all write targets against the actual immutable template."""
    try:
        mapping = DocxMapping.model_validate(value)
    except ValidationError:
        raise AppError(
            "VALIDATION_ERROR", 422, "DOCX 양식의 매핑 형식을 확인하세요."
        ) from None
    tables = document.tables
    for table in tables:
        _mapping_required(1 <= len(table.columns) <= 12 and bool(table.rows))
        for row in table.rows:
            cells = [_Cell(cell, table) for cell in row._tr.tc_lst]
            _mapping_required(
                row.grid_cols_before
                + sum(cell.grid_span for cell in cells)
                + row.grid_cols_after
                == len(table.columns)
                and all(cell._tc.vMerge is None and not cell.tables for cell in cells)
            )
    by_table = {repeat.table: repeat for repeat in mapping.repeats}
    _mapping_required(len(by_table) == len(mapping.repeats))
    _mapping_required(all(1 <= number <= len(tables) for number in by_table))
    if mapping.approval_table is not None:
        number = mapping.approval_table
        _mapping_required(number <= len(tables) and number not in by_table)
        table = tables[number - 1]
        _mapping_required(len(table.rows) >= 2)
        for row in table.rows[1:]:
            for cell in row.cells:
                _validate_placeholder(cell, None)
    covered = set()
    targets = set()
    _mapping_required(sum(repeat.from_followups for repeat in mapping.repeats) <= 1)
    for repeat in mapping.repeats:
        _mapping_required(repeat.from_followups != (repeat.section_id is not None))
        if repeat.from_followups:
            _mapping_required(
                len(repeat.headers) == 3
                and repeat.source_table == 1
                and repeat.expense_totals is None
            )
        else:
            covered.add(repeat.section_id)
        _validate_repeat(tables[repeat.table - 1], repeat)
    for field in mapping.fields:
        _mapping_required(
            field.table <= len(tables) and field.table != mapping.approval_table
        )
        _mapping_required((field.source == "section") == (field.section_id is not None))
        if field.section_id is not None:
            covered.add(field.section_id)
        target = (field.table, field.row, field.column)
        _mapping_required(target not in targets)
        targets.add(target)
        cell = template_cell(tables[field.table - 1], field.row, field.column)
        _mapping_required(not cell.text.strip())
        repeat = by_table.get(field.table)
        if repeat:
            _mapping_required(field.row < repeat.first_row - 1)
    _mapping_required(covered == section_ids)
    return mapping


def _validate_repeat(table: Table, repeat: RepeatedRows) -> None:
    _mapping_required(2 <= repeat.first_row <= repeat.last_row <= len(table.rows))
    width = len(table.columns)
    headers = table.rows[repeat.first_row - 2].cells
    _mapping_required(
        len(repeat.headers) == width
        and len(headers) == width
        and [cell.text.strip() for cell in headers] == repeat.headers
        and all(repeat.headers)
        and len(set(repeat.headers)) == width
    )
    totals = repeat.expense_totals
    for number in range(repeat.first_row, repeat.last_row + 1):
        row = table.rows[number - 1]
        _mapping_required(
            len(row._tr.tc_lst) == width
            and len(row.cells) == width
            and all(cell._tc.vMerge is None for cell in row.cells)
        )
        for column, cell in enumerate(row.cells, start=1):
            formula = None
            if totals and column == totals.amount_column:
                supply = chr(64 + min(totals.supply_column, totals.tax_column))
                tax = chr(64 + max(totals.supply_column, totals.tax_column))
                formula = f"=SUM({supply}{number}:{tax}{number})"
            _validate_placeholder(cell, formula)
    if totals:
        columns = {totals.supply_column, totals.tax_column, totals.amount_column}
        _mapping_required(
            repeat.last_row < totals.total_row <= len(table.rows)
            and len(columns) == 3
            and max(columns) <= width
        )
        for column in columns:
            cell = template_cell(table, totals.total_row, column)
            label = chr(64 + column)
            _validate_placeholder(
                cell, f"=SUM({label}{repeat.first_row}:{label}{repeat.last_row})"
            )


def _validate_placeholder(cell: _Cell, allowed_formula: str | None) -> None:
    markup = cell._tc
    _mapping_required(
        not markup.xpath(
            ".//w:fldSimple | .//w:drawing | .//w:pict | .//w:object | .//w:hyperlink | .//w:sdt"
        )
    )
    instructions = [node.text or "" for node in markup.xpath(".//w:instrText")]
    if not instructions:
        _mapping_required(not cell.text.strip() and not markup.xpath(".//w:fldChar"))
        return
    expression, suffix, number_format = "".join(instructions).strip().partition(r"\#")
    _mapping_required(
        allowed_formula is not None
        and expression.strip() == allowed_formula
        and (not suffix or number_format.strip() == '"#,##0"')
        and cell.text.strip() == "0"
    )


def replace_template_rows(
    table: Table, first_row: int, last_row: int, rows: list[list[str]]
) -> None:
    """Replace the placeholder range without shifting any trailing static content."""
    placeholders = table.rows[first_row - 1 : last_row]
    prototype = placeholders[0]._tr
    previous = prototype
    for values in rows or [[""] * len(table.columns)]:
        duplicate = deepcopy(prototype)
        previous.addnext(duplicate)
        previous = duplicate
        for cell, value in zip(_Row(duplicate, table).cells, values, strict=True):
            cell.text = value
    for row in placeholders:
        row._tr.getparent().remove(row._tr)
