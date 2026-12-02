"""Apply report and recipient rules to an approved DOCX template."""

import re

from docx.document import Document as DocxDocument
from docx.table import Table

from app.core.exceptions import require
from app.platform.docx_output import (
    DocxMapping,
    ExpenseTotals,
    RepeatedRows,
    replace_template_rows,
    template_cell,
)


def fill_docx(
    document: DocxDocument, mapping: DocxMapping, body: dict, values: dict[str, str]
) -> dict:
    """Fill from an already filtered report, and return content outside mapped cells."""
    tables = document.tables
    sections = {section["id"]: section for section in body["sections"]}
    mapped_text = set()
    mapped_tables: set[tuple[str, int]] = set()
    for field in mapping.fields:
        if field.section_id is None:
            value = values.get(field.source, "")
        else:
            value = sections.get(field.section_id, {}).get("text", "")
            mapped_text.add(field.section_id)
        template_cell(tables[field.table - 1], field.row, field.column).text = value

    followups = body["followups"]
    for repeat in mapping.repeats:
        table = tables[repeat.table - 1]
        if repeat.from_followups:
            _fill_table(
                table,
                repeat,
                [
                    [
                        action.get(key, "")
                        for key in ("description", "assignee_name", "deadline_at")
                    ]
                    for action in followups
                ],
            )
            followups = [
                {"description": action["description"], "locations": action["locations"]}
                for action in followups
                if action.get("locations")
            ]
            continue
        index = repeat.source_table - 1
        section_tables = sections.get(repeat.section_id, {}).get("tables", [])
        if index < len(section_tables):
            source = section_tables[index]
            require(
                source["headers"] == repeat.headers
                and all(len(row) == len(repeat.headers) for row in source["rows"]),
                "INVALID_CONTENT",
                422,
                "보고서 표의 열이 양식 정의와 일치하지 않습니다.",
            )
            rows = [list(row) for row in source["rows"]]
        else:
            rows = []
        _fill_table(table, repeat, rows)
        mapped_tables.add((repeat.section_id, index))

    remaining = []
    for section in body["sections"]:
        section_id = section["id"]
        text = "" if section_id in mapped_text else section["text"]
        extra_tables = [
            table
            for index, table in enumerate(section.get("tables", []))
            if (section_id, index) not in mapped_tables
        ]
        if text or extra_tables or section.get("locations"):
            remaining.append({**section, "text": text, "tables": extra_tables})
    return {"sections": remaining, "followups": followups}


def _fill_table(table: Table, repeat: RepeatedRows, rows: list[list[str]]) -> None:
    if repeat.expense_totals:
        _fill_expense_totals(table, repeat.expense_totals, rows)
    replace_template_rows(table, repeat.first_row, repeat.last_row, rows)


def _fill_expense_totals(
    table: Table, totals: ExpenseTotals, rows: list[list[str]]
) -> None:
    supply, tax, amount = (
        totals.supply_column - 1,
        totals.tax_column - 1,
        totals.amount_column - 1,
    )
    amounts = []
    for row in rows:
        supply_value, tax_value = _won(row[supply]), _won(row[tax])
        total = (
            None
            if supply_value is None or tax_value is None
            else supply_value + tax_value
        )
        amounts.append((supply_value, tax_value, total))
        row[amount] = "확인 필요" if total is None else f"{total:,}"
    for index, column in enumerate((supply, tax, amount)):
        values = [row[index] for row in amounts]
        cell = template_cell(table, totals.total_row, column + 1)
        if not values:
            cell.text = ""
        elif None in values:
            cell.text = "확인 필요"
        else:
            cell.text = f"{sum(values):,}"


def _won(value: str) -> int | None:
    number = value.strip().removesuffix("원").strip()
    if not re.fullmatch(r"[+-]?(?:[0-9]{1,15}|[0-9]{1,3}(?:,[0-9]{3}){1,4})", number):
        return None
    return int(number.replace(",", ""))
