"""Translate the approved native DOCX maps into the shared flow document."""

from docx.table import Table

from app.core.contracts import SCHEMAS, digest, validate
from app.core.exceptions import require
from app.core.template_payload import DOCX_MAPPING, USER_AUTHORED_SECTIONS
from app.modules.report import native_expense
from app.modules.report.native_flow import RENDERER_KEY
from app.modules.settings import template_writing_guide
from app.platform.docx_output import RepeatedRows, open_docx, parse_mapping
from app.platform.storage.files import sha

APPROVED_VERSIONS = {
    "weekly_report": 2,
    "periodic_report": 1,
    "meeting_minutes": 1,
    "expense_approval": 1,
}
GROUP = "report"
STRING = {"type": "string", "maxLength": 20000}
SYSTEM_FIELDS = {
    "author": "author",
    "created_date": "created_date",
    "period": "report_period",
}


def _object(properties: dict, *, required: bool = False) -> dict:
    schema = {"type": "object", "properties": properties, "additionalProperties": False}
    if required:
        schema["required"] = list(properties)
    return schema


def _block(key: str, kind: str, *, required: bool = False, **content) -> dict:
    return {
        "id": key,
        "kind": kind,
        "style": {},
        "visibility_group": GROUP,
        "required_display": required,
        **content,
    }


def _field(key: str, label: str, origin: str, *, required: bool = False) -> dict:
    return _block(
        key,
        "field",
        required=required,
        label=label,
        level="paragraph",
        binding={"origin": origin, "field_id": key},
    )


def _fixed(key: str, text: str, level: str, *, required: bool = False) -> dict:
    return _block(key, "fixed", required=required, text=text, level=level)


def _table(
    key: str, title: str, table: Table, columns: dict, *, protected: bool
) -> dict:
    widths = [column.width.pt for column in table.columns]
    width = sum(widths)
    return _block(
        key,
        "table",
        required=protected,
        title=title,
        repeat_header=True,
        empty_policy="empty_message",
        row_source={"origin": "facts" if protected else "authored", "field_id": key},
        columns=[
            {
                "id": name,
                "title": label,
                "binding": {"kind": "row", "field_id": name},
                "role": "fact" if protected else "authored",
                "style": {
                    "column_width_pct": 100 * width_pt / width,
                    **(
                        {"text_align": "right"}
                        if name in native_expense.AMOUNTS
                        else {}
                    ),
                },
            }
            for (name, label), width_pt in zip(columns.items(), widths, strict=True)
        ],
    )


def _row_schema(columns: dict[str, str], *, facts: bool) -> dict:
    cell = {"type": "object"} if facts else STRING
    return _object(
        {
            "order": {"type": "array", "items": {"type": "string"}},
            "rows": {
                "type": "object",
                "additionalProperties": _object(
                    {
                        name: {**cell, "description": label}
                        for name, label in columns.items()
                    },
                    required=facts,
                ),
            },
        },
        required=True,
    )


def _repeat_columns(repeat: RepeatedRows) -> tuple[str, dict[str, str]]:
    if repeat.expense_totals:
        names = native_expense.COLUMNS
    elif repeat.from_followups:
        names = ("action", "assignee", "deadline")
    else:
        names = [f"column_{number}" for number in range(1, len(repeat.headers) + 1)]
    return repeat.section_id or "meeting_followups", dict(
        zip(names, repeat.headers, strict=True)
    )


def _cell_label(table: Table, row: int, column: int, fallback: str) -> str:
    if row == 2 and len(table.rows) == 2 and len(table.columns) == 3:
        return table.cell(0, column - 1).text.strip()
    if column == 2:
        return table.cell(row - 1, 0).text.strip() or fallback
    return fallback


def _required_text_sections(schema: dict) -> set[str]:
    rules = schema["x-report-body-schema"]["properties"]["sections"]["allOf"]
    return {
        rule["contains"]["properties"]["id"]["const"]
        for rule in rules
        if "text" in rule["contains"].get("required", [])
    }


def convert(legacy: dict, markdown: bytes, docx: bytes) -> dict:
    schema = legacy["schema"]
    title = schema["title"]
    document = open_docx(docx)
    sections = {section["id"]: section["title"] for section in schema["sections"]}
    mapping = parse_mapping(document, schema[DOCX_MAPPING], sections.keys())
    repeats = {repeat.table: repeat for repeat in mapping.repeats}
    authored, facts, fields, blocks = {}, {}, [], []
    user_only = ["department", *schema.get(USER_AUTHORED_SECTIONS, ())]
    required_text = _required_text_sections(schema)
    heading = ""

    def add(key: str, label: str, spec: dict, origin: str, *, required=False) -> None:
        (facts if origin == "facts" else authored)[key] = spec
        fields.append(
            {
                "field_id": key,
                "origin": origin,
                "meaning": label,
                "value_type": "rows"
                if "rows" in spec.get("properties", {})
                else "text",
                "unit": "none",
                "required_for_completion": required,
            }
        )

    table_number = 0
    for element in document.iter_inner_content():
        if not isinstance(element, Table):
            value = element.text.strip()
            if (
                not value
                or value == title
                or value == f"{title} · 계속"
                or value.startswith("Word:")
            ):
                continue
            if element.style.name.startswith("Heading"):
                heading = value
            else:
                blocks.append(_fixed(f"paragraph_{len(blocks)}", value, "paragraph"))
            continue

        table_number += 1
        if table_number == mapping.approval_table:
            label = " | ".join(cell.text for cell in element.rows[0].cells)
            blocks.append(_fixed("approval_heading", heading, "heading", required=True))
            blocks.append(_fixed("approval_record", label, "paragraph", required=True))
        elif repeat := repeats.get(table_number):
            key, columns = _repeat_columns(repeat)
            protected = repeat.expense_totals is not None
            origin = "facts" if protected else "authored"
            add(
                key,
                heading,
                _row_schema(columns, facts=protected),
                origin,
                required=protected,
            )
            blocks.append(_table(key, heading, element, columns, protected=protected))
        else:
            if heading and len(element.columns) > 1:
                blocks.append(_fixed(f"heading_{table_number}", heading, "heading"))
            for binding in mapping.fields:
                if binding.table != table_number:
                    continue
                section_id = binding.section_id
                if section_id:
                    key, origin = section_id, "authored"
                    fallback = sections[key]
                    spec = STRING
                else:
                    key, origin = SYSTEM_FIELDS[binding.source], "facts"
                    fallback = key
                    spec = {"type": "object"}
                label = (
                    heading
                    if heading and len(element.columns) == 1
                    else _cell_label(element, binding.row, binding.column, fallback)
                )
                add(key, label, spec, origin, required=key in required_text)
                blocks.append(
                    _field(
                        key,
                        label,
                        origin,
                        required=origin == "facts"
                        or bool(heading and len(element.columns) == 1),
                    )
                )
                if binding.source == "author":
                    department = element.cell(0, 1).text
                    add("department", department, STRING, "authored")
                    blocks.append(_field("department", department, "authored"))
        heading = ""

    require(
        set(sections) <= authored.keys() | facts.keys()
        and "approval_record" in {block["id"] for block in blocks}
        and len(blocks) == len({block["id"] for block in blocks}),
        "INVALID_CONTENT",
        422,
    )
    expense = legacy["template_key"] == "expense_approval"
    writing_guide = (
        template_writing_guide(markdown)
        + "\n\n등록 정의의 작성 가능 필드만 입력한다. 표는 order와 rows를 사용한다. "
        "현재 근거에서 확인되지 않는 날짜, 담당자, 금액, 진행률, 결정 및 결재 결과는 기록하지 않는다. "
        "소속부서와 사용자 직접 작성 항목은 비운다."
    )
    definition = {
        "definition_format": "flow_v2",
        "template_key": legacy["template_key"],
        "title": title,
        "catalog_visibility": "official",
        "owner": {"kind": "public"},
        "facts_schema": _object(facts, required=True),
        "authored_schema": _object(authored),
        "fields": fields,
        "writing_guide": writing_guide,
        "calculation_plan": (
            native_expense.plan()
            if expense
            else {"mode": "none", "input_roles": [], "outputs": []}
        ),
        "document_spec": {
            "page": {
                "size": "A4",
                "orientation": "portrait",
                "margin_pt": document.sections[0].left_margin.pt,
                "header": "",
                "footer": "",
                "page_numbers": True,
            },
            "groups": [{"id": GROUP, "title": title}],
            "blocks": blocks,
            "default_style": {},
        },
        "sample_data": {
            "facts": {},
            "authored": {},
            "label": "승인 양식 원본 (빈 양식)",
        },
        "asset_keys": [],
        "render_spec": {
            "renderer_key": RENDERER_KEY,
            "font_manifest_sha256": None,
            "layout_version": 1,
        },
        "source_definition_digest": digest(
            {
                "approved_definition": legacy,
                "md_sha256": sha(markdown),
                "docx_sha256": sha(docx),
            }
        ),
        "scope_schema": _object({}),
    }
    validate(SCHEMAS["TemplateDefinition"], definition)
    return {**definition, USER_AUTHORED_SECTIONS: user_only}
