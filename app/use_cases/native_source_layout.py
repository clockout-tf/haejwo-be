"""Preserve approved DOCX grids using the shared flow table contract."""

from copy import deepcopy

from docx.document import Document as DocxDocument
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn
from docx.table import Table

from app.core.contracts import SCHEMAS, digest, validate
from app.core.template_payload import (
    DOCX_MAPPING,
    FLOW_PRINT_LAYOUT,
    public_template_schema,
)
from app.modules.report.flow_print_layout import validate_profile
from app.platform.docx_output import open_docx, parse_mapping
from app.use_cases.native_definition import (
    SYSTEM_FIELDS,
    _block,
    _object,
    _repeat_columns,
    convert,
)


def _fill(cell) -> str | None:
    shading = cell._tc.tcPr.find(qn("w:shd")) if cell._tc.tcPr is not None else None
    value = shading.get(qn("w:fill")) if shading is not None else None
    return "#" + value.upper() if value and len(value) == 6 else None


def _header_style(table: Table) -> dict:
    row = table.rows[0]
    style = {}
    if row.height is not None:
        style["min_row_height_pt"] = row.height.pt
    if all(
        cell.paragraphs[0].alignment == WD_ALIGN_PARAGRAPH.CENTER for cell in row.cells
    ):
        style["text_align"] = "center"
    if all(
        cell.vertical_alignment == WD_CELL_VERTICAL_ALIGNMENT.CENTER
        for cell in row.cells
    ):
        style["vertical_align"] = "middle"
    return style


def _field_binding(binding) -> dict:
    return {
        "kind": "field",
        "ref": {
            "origin": "authored" if binding.section_id else "facts",
            "field_id": binding.section_id or SYSTEM_FIELDS[binding.source],
        },
    }


def _static_grid(number: int, table: Table, mapping, heading: str) -> tuple[dict, dict]:
    approval = number == mapping.approval_table
    header = number == 1 or approval
    key = (
        "native_metadata"
        if number == 1
        else "approval_record"
        if approval
        else f"native_grid_{number}"
    )
    first_row = 1 if header else 0
    row_ids = [f"row_{row + 1}" for row in range(first_row, len(table.rows))]
    bindings = {
        (item.row - 1, item.column - 1): _field_binding(item)
        for item in mapping.fields
        if item.table == number
    }
    if number == 1:
        bindings[(1, 1)] = {
            "kind": "field",
            "ref": {"origin": "authored", "field_id": "department"},
        }
    widths = [column.width.pt for column in table.columns]
    columns = []
    for column_index, width in enumerate(widths):
        row_bindings = {
            f"row_{row + 1}": bindings.get(
                (row, column_index),
                {"kind": "fixed", "text": table.cell(row, column_index).text},
            )
            for row in range(first_row, len(table.rows))
        }
        origins = {
            value["ref"]["origin"]
            for value in row_bindings.values()
            if value["kind"] == "field"
        }
        style = {"column_width_pct": width * 100 / sum(widths)}
        if not header and (background := _fill(table.cell(0, column_index))):
            style.update(background=background, bold=True)
        columns.append(
            {
                "id": f"column_{column_index + 1}",
                "title": table.cell(0, column_index).text.strip()
                if header
                else heading or "내용",
                "binding": {"kind": "fixed", "text": ""},
                "row_bindings": row_bindings,
                "role": "fact"
                if "facts" in origins
                else "authored"
                if "authored" in origins
                else "fixed",
                "style": style,
            }
        )
    block = _block(
        key,
        "table",
        required=True,
        title=heading,
        repeat_header=header,
        empty_policy="empty_message",
        row_source={"origin": "facts", "field_id": key},
        columns=columns,
    )
    row_spec = _object(
        {
            "order": {"type": "array", "items": {"type": "string"}, "const": row_ids},
            "rows": _object({row: _object({}) for row in row_ids}, required=True),
        },
        required=True,
    )
    return block, row_spec


def _source_theme(document: DocxDocument) -> dict:
    normal = document.styles["Normal"].font
    title = document.styles["Title"].font
    borders = document.styles["Title"].element.xpath("./w:pPr/w:pBdr/w:bottom")
    footer_runs = [
        run
        for paragraph in document.sections[0].footer.paragraphs
        for run in paragraph.runs
        if run.text
    ]
    return {
        "accent": "#" + borders[0].get(qn("w:color")),
        "foreground": "#" + str(normal.color.rgb),
        "muted": "#" + str(footer_runs[0].font.color.rgb),
        "default_font_size_pt": normal.size.pt,
        "body_line_height": document.styles["Normal"].paragraph_format.line_spacing,
        "title_size_pt": title.size.pt,
    }


def convert_source_layout(legacy: dict, markdown: bytes, docx: bytes) -> dict:
    """Opt in to a new version; never reinterpret stored legacy flow versions."""
    result = deepcopy(convert(legacy, markdown, docx))
    document = open_docx(docx)
    schema = legacy["schema"]
    theme = _source_theme(document)
    mapping = parse_mapping(
        document, schema[DOCX_MAPPING], {row["id"] for row in schema["sections"]}
    )
    repeats = {repeat.table: repeat for repeat in mapping.repeats}
    old_tables = {
        block["id"]: block
        for block in result["document_spec"]["blocks"]
        if block["kind"] == "table"
    }
    blocks = [
        _block(
            "native_title",
            "fixed",
            text=schema["title"],
            level="heading",
            required=True,
        )
    ]
    blocks[0]["style"] = {
        "font_size_pt": theme["title_size_pt"],
        "foreground": theme["foreground"],
        "bold": True,
        "space_after_pt": document.styles["Title"].paragraph_format.space_after.pt,
    }
    policies = {}
    number, heading = 0, ""
    page_breaks, pending_break = set(), False
    for element in document.iter_inner_content():
        if not isinstance(element, Table):
            pending_break = (
                pending_break
                or bool(element._p.xpath('.//w:br[@w:type="page"]'))
                or bool(element.paragraph_format.page_break_before)
            )
            text = element.text.strip()
            if (
                not text
                or text in {schema["title"], schema["title"] + " · 계속"}
                or text.startswith("Word:")
            ):
                continue
            if element.style.name.startswith("Heading"):
                heading = text
            else:
                blocks.append(
                    _block(
                        f"source_paragraph_{len(blocks)}",
                        "fixed",
                        text=text,
                        level="paragraph",
                    )
                )
            continue
        number += 1
        if repeat := repeats.get(number):
            key, _ = _repeat_columns(repeat)
            block = deepcopy(old_tables[key])
            block["title"] = heading
            if not repeat.expense_totals:
                rows_schema = result["authored_schema"]["properties"][key][
                    "properties"
                ]["rows"]
                rows_schema["properties"] = {
                    f"source_row_{row}": deepcopy(rows_schema["additionalProperties"])
                    for row in range(repeat.first_row, repeat.last_row + 1)
                }
                seed_rows = {
                    row_id: {name: "" for name in row_schema["properties"]}
                    for row_id, row_schema in rows_schema["properties"].items()
                }
                result["authored_schema"]["properties"][key]["default"] = {
                    "order": list(seed_rows),
                    "rows": seed_rows,
                }
            if repeat.expense_totals:
                block["row_source"]["field_id"] = "expense_details"
                for name in ("expense_details", "expense_total"):
                    result["facts_schema"]["properties"][name] = deepcopy(
                        result["facts_schema"]["properties"][key]
                    )
                    result["facts_schema"]["required"].append(name)
                    result["fields"].append(
                        {
                            "field_id": name,
                            "origin": "facts",
                            "meaning": "원본 지출 표의 상세/총계 행",
                            "value_type": "rows",
                            "unit": "none",
                            "required_for_completion": True,
                        }
                    )
                result["calculation_plan"]["outputs"].extend(
                    ["expense_details", "expense_total"]
                )
                result["facts_schema"]["properties"]["expense_details"]["properties"][
                    "order"
                ]["default"] = [
                    f"source_empty_{row}"
                    for row in range(repeat.first_row, repeat.last_row + 1)
                ]
                for column in block["columns"]:
                    if column["id"].endswith("_krw"):
                        column.update(display_decimals=0, thousands_separator=True)
                    elif column["id"] == "expense_date":
                        # A full ISO date fits the source column at this size.
                        column["style"]["font_size_pt"] = 9
        else:
            block, row_spec = _static_grid(number, element, mapping, heading)
            key = block["id"]
            result["facts_schema"]["properties"][key] = row_spec
            result["facts_schema"]["required"].append(key)
            result["fields"].append(
                {
                    "field_id": key,
                    "origin": "facts",
                    "meaning": "원본 고정 표의 행 구조",
                    "value_type": "rows",
                    "unit": "none",
                    "required_for_completion": True,
                }
            )
        if pending_break:
            page_breaks.add(block["id"])
            pending_break = False
        has_header = bool(repeat) or number == 1 or number == mapping.approval_table
        body_rows = (
            element.rows[repeat.first_row - 1 : repeat.last_row]
            if repeat
            else element.rows[1:]
            if has_header
            else element.rows
        )
        minimum_height = min(
            row.height.pt for row in body_rows if row.height is not None
        )
        block["style"] = {
            "font_size_pt": 10,
            "padding_pt": 4,
            "min_row_height_pt": minimum_height,
            "space_after_pt": 7,
        }
        blocks.append(block)
        policies[block["id"]] = {
            **({"header_style": _header_style(element)} if has_header else {}),
            "header_background": _fill(element.cell(0, 0)) or "#F0F3F5",
            "header_foreground": theme["foreground"],
            "border_color": "#CBD2D9",
            "border_width_pt": 0.625,
            "row_rule": "grid",
            "column_widths_pct": {
                column["id"]: column["style"]["column_width_pct"]
                for column in block["columns"]
            },
            "suppress_header": not has_header,
            "suppress_title": not bool(heading),
            "title_style": {
                "font_size_pt": 12,
                "bold": True,
                "space_after_pt": 4,
            },
        }
        if not repeat or not repeat.expense_totals:
            source_rows = (
                range(repeat.first_row - 1, repeat.last_row)
                if repeat
                else range(1 if has_header else 0, len(element.rows))
            )
            policies[block["id"]]["cell_styles"] = {
                (f"source_row_{row + 1}" if repeat else f"row_{row + 1}"): {
                    column["id"]: {
                        "min_row_height_pt": element.rows[row].height.pt,
                    }
                    for column in block["columns"]
                }
                for row in source_rows
                if element.rows[row].height is not None
            }
        if repeat and repeat.expense_totals:
            footer = deepcopy(block)
            footer["style"]["min_row_height_pt"] = element.rows[-1].height.pt
            footer.update(
                id="expense_total",
                title="",
                row_source={"origin": "facts", "field_id": "expense_total"},
            )
            # Grouped footer label spans the first five source columns. Let its
            # group width apply, rather than the first member's individual width.
            for column in footer["columns"][:5]:
                column["style"].pop("column_width_pct", None)
            blocks.append(footer)
            policies[footer["id"]] = {
                **policies[block["id"]],
                "continuation_of": block["id"],
                "suppress_header": True,
                "suppress_title": True,
                "column_groups": [
                    {
                        "id": "total_label",
                        "title": "총 지출금액",
                        "column_ids": [column["id"] for column in block["columns"][:5]],
                        "width_pct": sum(
                            column["style"]["column_width_pct"]
                            for column in block["columns"][:5]
                        ),
                    },
                    *[
                        {
                            "id": column["id"],
                            "title": column["title"],
                            "column_ids": [column["id"]],
                            "width_pct": column["style"]["column_width_pct"],
                        }
                        for column in block["columns"][5:]
                    ],
                ],
            }
            policies[footer["id"]]["column_widths_pct"] = {
                group["id"]: group["width_pct"]
                for group in policies[footer["id"]]["column_groups"]
            }
        heading = ""
    section = document.sections[0]
    header_paragraphs = [p for p in section.header.paragraphs if p.text]
    header_run = next(
        (run for p in header_paragraphs for run in p.runs if run.text), None
    )
    header_style = {"border_style": "none"}
    if header_run is not None:
        if header_run.font.size is not None:
            header_style["font_size_pt"] = header_run.font.size.pt
        if header_run.font.color.rgb is not None:
            header_style["foreground"] = "#" + str(header_run.font.color.rgb)
        if header_run.bold is not None:
            header_style["bold"] = header_run.bold
    profile = {
        "version": 1,
        "title_block_id": "native_title",
        "page": {
            "width_pt": section.page_width.pt,
            "height_pt": section.page_height.pt,
            **{
                f"margin_{side}_pt": getattr(section, f"{side}_margin").pt
                for side in ("top", "right", "bottom", "left")
            },
        },
        "theme": theme,
        "show_section_rule": True,
        "header_text": "\n".join(p.text for p in header_paragraphs),
        "header_style": header_style,
        "footer_text": "\n".join(p.text for p in section.footer.paragraphs if p.text),
        "footer_align": "right",
        "footer_style": {
            "font_size_pt": 8,
            "foreground": theme["muted"],
            "border_style": "none",
        },
        "rows": [
            {
                "regions": [{"width_pct": 100, "block_ids": [block["id"]]}],
                **({"page_break_before": True} if block["id"] in page_breaks else {}),
            }
            for block in blocks
        ],
        "tables": policies,
    }
    result["document_spec"]["blocks"] = blocks
    result[FLOW_PRINT_LAYOUT] = profile
    result["render_spec"]["layout_version"] = 2
    result["source_definition_digest"] = digest(
        {
            "previous_conversion": result["source_definition_digest"],
            "source_layout_version": 1,
            "document_spec": result["document_spec"],
            "print_layout": profile,
        }
    )
    validate(SCHEMAS["TemplateDefinition"], public_template_schema(result))
    validate_profile(profile, result["document_spec"])
    return result
