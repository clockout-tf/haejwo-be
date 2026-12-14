"""정식 v2 본문과 편집할 수 있는 필드를 구분한다."""

from copy import deepcopy

from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import SchemaError

from app.core.contracts import SCHEMAS, validate
from app.core.exceptions import AppError, require
from app.modules.report.flow_print_layout import (
    fact_column_ids,
    inactive_writing_fields,
    repeat_table_instance_id,
    rows_for_parent,
)
from app.modules.report.flow_table_columns import expand_dynamic_columns
from app.modules.report.public_print_layout import PUBLIC_LAYOUT_SOURCE_HASHES

BODY_FORMAT = "template_data_v2"


def empty_layout() -> dict[str, list]:
    return {"block_order": [], "hidden_block_ids": [], "tables": [], "styles": []}


def _check_inline_schema(schema: dict) -> None:
    def visit(item: object, depth=0) -> None:
        require(depth <= 32, "INVALID_CONTENT", 422)
        if isinstance(item, dict):
            require(
                not item.keys() & {"$ref", "$dynamicRef", "$recursiveRef", "$id"},
                "INVALID_CONTENT",
                422,
            )
            for value in item.values():
                visit(value, depth + 1)
        elif isinstance(item, list):
            for value in item:
                visit(value, depth + 1)

    visit(schema)
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as error:
        raise AppError(
            "INVALID_CONTENT", 422, "양식 필드 검증 규칙을 확인하세요."
        ) from error


def validate_inline(schema: dict, value: object) -> None:
    _check_inline_schema(schema)
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    require(validator.is_valid(value), "INVALID_CONTENT", 422)


def is_flow(body: dict) -> bool:
    return body.get("body_format") == BODY_FORMAT


def editable_body(body: dict) -> dict:
    return {
        "body_format": BODY_FORMAT,
        "authored": body["data"]["authored"],
        "authored_evidence": body["data"]["authored_evidence"],
        "layout_patch": body["layout_patch"],
        "followups": body["followups"],
    }


def _validate_row_sets(values: dict) -> None:
    for field in values.values():
        if isinstance(field, dict) and "order" in field and "rows" in field:
            require(
                set(field["order"]) == field["rows"].keys(),
                "INVALID_CONTENT",
                422,
            )


def _validate_editor_layout(body: dict, definition: dict) -> set[str]:
    layout = body["layout_patch"]
    source = definition["document_spec"]["blocks"]
    block_ids = {block["id"] for block in source}
    require(set(layout["hidden_block_ids"]) <= block_ids, "INVALID_CONTENT", 422)
    order = layout["block_order"]
    require(not order or set(order) == block_ids, "INVALID_CONTENT", 422)
    seen = set()
    custom_keys = set()
    for patch in layout["tables"]:
        require(patch["table_id"] not in seen, "INVALID_CONTENT", 422)
        seen.add(patch["table_id"])
        cells = set()
        for cell in patch["custom_cells"]:
            pair = (cell["row_id"], cell["column_id"])
            key = cell["authored_field_id"]
            require(
                pair not in cells and key not in custom_keys, "INVALID_CONTENT", 422
            )
            require(
                cell["row_id"] in patch["row_order"]
                and cell["column_id"] in patch["column_order"],
                "INVALID_CONTENT",
                422,
            )
            cells.add(pair)
            custom_keys.add(key)
    return custom_keys


def _fact_source_tables(
    definition: dict, data: dict
) -> dict[str, tuple[dict, str | None]]:
    tables = {
        block["id"]: (expand_dynamic_columns(block, data), None)
        for block in definition["document_spec"]["blocks"]
        if block["kind"] == "table"
    }
    for repeat in definition["document_spec"]["blocks"]:
        if repeat["kind"] != "repeat":
            continue
        reference = repeat["row_source"]
        parents = data[reference["origin"]].get(reference["field_id"])
        if not isinstance(parents, dict) or "order" not in parents:
            continue
        for parent_id in parents["order"]:
            for child in repeat["item_blocks"]:
                if child["kind"] != "child_table":
                    continue
                table_id = repeat_table_instance_id(
                    repeat["id"], child["id"], parent_id
                )
                tables[table_id] = (expand_dynamic_columns(child, data), parent_id)
    return tables


def _require_fact_source_preserved(
    layout_patch: dict, data: dict, definition: dict
) -> None:
    tables = _fact_source_tables(definition, data)
    patches = {item["table_id"]: item for item in layout_patch["tables"]}
    for table_id, (table, parent_id) in tables.items():
        row_source = table["row_source"]
        if row_source["origin"] != "facts":
            continue
        patch = patches.get(table_id)
        if patch is None:
            continue
        source = data["facts"].get(row_source["field_id"])
        if not isinstance(source, dict) or not {"order", "rows"} <= source.keys():
            continue
        row_ids = source["order"]
        if parent_id is not None:
            row_ids = rows_for_parent(source, table["parent_field_id"], parent_id)[
                "order"
            ]
        require(
            set(row_ids) <= set(patch["row_order"])
            and fact_column_ids(table) <= set(patch["column_order"]),
            "INVALID_CONTENT",
            422,
            "계산 사실 표의 원본 행과 사실 열은 삭제할 수 없습니다.",
        )


def validate_body(body: dict, definition: dict, *, completing: bool = False) -> None:
    validate(SCHEMAS["TemplateDataV2"], body)
    data = body["data"]
    facts, authored, provenance = data["facts"], data["authored"], data["provenance"]
    custom = _validate_editor_layout(body, definition)
    authored_schema = deepcopy(definition["authored_schema"])
    properties = authored_schema.setdefault("properties", {})
    semantic = {item["field_id"] for item in definition["fields"]}
    require(not (custom & (properties.keys() | semantic)), "INVALID_CONTENT", 422)
    for key in custom:
        properties[key] = {"type": "string", "maxLength": 20000}
    require(authored.keys() <= properties.keys(), "INVALID_CONTENT", 422)
    validate_inline(authored_schema, authored)
    validate_inline(definition["facts_schema"], facts)
    _validate_row_sets(facts)
    _validate_row_sets(authored)
    _validate_storyboard_sources(definition, facts, authored)
    for item in facts.values():
        values = (
            (cell for row in item["rows"].values() for cell in row.values())
            if "rows" in item
            else (item,)
        )
        for fact in values:
            require(
                set(fact["evidence_ids"]) <= provenance.keys(), "INVALID_CONTENT", 422
            )
    for key, evidence in data["authored_evidence"].items():
        require(
            key in authored and set(evidence) <= provenance.keys(),
            "INVALID_CONTENT",
            422,
        )
    if completing:
        _require_completion_fields(body, definition)


def _validate_storyboard_sources(definition: dict, facts: dict, authored: dict) -> None:
    if definition.get("template_key") != "D01-02" or not any(
        block.get("id") == "storyboards"
        and block.get("row_source") == {"origin": "authored", "field_id": "storyboards"}
        for block in definition["document_spec"]["blocks"]
    ):
        return
    source_ids = set(facts.get("source_questions", {}).get("order", []))
    board_ids = set(authored.get("storyboards", {}).get("order", []))
    steps = authored.get("story_steps", {}).get("rows", {}).values()
    require(
        board_ids <= source_ids
        and all(
            not row.get("story_id") or row["story_id"] in source_ids for row in steps
        ),
        "INVALID_CONTENT",
        422,
    )


def _require_completion_fields(body: dict, definition: dict) -> None:
    data = body["data"]
    _require_fact_source_preserved(body["layout_patch"], data, definition)
    conditional_rows = _required_public_rows(definition, data)
    conditional_rows.update(inactive_writing_fields(definition, data["facts"]))
    from app.modules.report.public_calculations.initial_layout import (
        initial_writing_cells,
    )

    for field in initial_writing_cells(definition, data["facts"]):
        value = data["authored"].get(field["field_id"])
        require(
            isinstance(value, str) and bool(value.strip()),
            "REQUIRED_FIELDS_UNCONFIRMED",
            422,
        )
    for field in definition["fields"]:
        if not field["required_for_completion"]:
            continue
        if field["field_id"] in conditional_rows:
            continue
        value = data[field["origin"]].get(field["field_id"])
        if field["origin"] == "facts":
            if field["value_type"] == "rows":
                valid = value and bool(value["order"])
            else:
                valid = (
                    value
                    and value["status"] == "available"
                    and value["value"] is not None
                )
        elif field["value_type"] == "rows":
            valid = value and bool(value["order"])
            if (
                valid
                and definition.get("owner") == {"kind": "public"}
                and definition.get("template_key") in PUBLIC_LAYOUT_SOURCE_HASHES
            ):
                valid = all(
                    all(
                        not isinstance(cell, str) or bool(cell.strip())
                        for cell in row.values()
                    )
                    for row in value["rows"].values()
                )
        else:
            valid = value is not None and (
                not isinstance(value, str) or bool(value.strip())
            )
        require(valid, "REQUIRED_FIELDS_UNCONFIRMED", 422)
    hidden = set(body["layout_patch"]["hidden_block_ids"])
    require(
        all(
            not block["required_display"] or block["id"] not in hidden
            for block in definition["document_spec"]["blocks"]
        ),
        "REQUIRED_FIELDS_UNCONFIRMED",
        422,
    )


def _required_public_rows(definition: dict, data: dict) -> set[str]:
    """Validate source-dependent authored rows in definitions opting into completion."""
    if definition.get("owner") != {"kind": "public"} or not any(
        field["origin"] == "authored" and field["required_for_completion"]
        for field in definition["fields"]
    ):
        return set()
    key = definition.get("template_key")
    required = {
        item["field_id"]
        for item in definition["fields"]
        if item["origin"] == "authored" and item["required_for_completion"]
    }
    links = set()
    for block in definition["document_spec"]["blocks"]:
        source = block.get("row_source") or {}
        if source.get("origin") != "facts":
            continue
        for part in block.get("columns", []) + block.get("item_blocks", []):
            binding = part.get("binding") or {}
            if (
                binding.get("kind") != "authored_overlay"
                or binding["field_id"] not in required
            ):
                continue
            field = binding["field_id"]
            links.add(field)
            source_ids = data["facts"][source["field_id"]]["order"]
            rows = data["authored"].get(field, {}).get("rows", {})
            for row_id in source_ids:
                value = rows.get(row_id, {}).get(binding["column_id"])
                require(
                    value is not None
                    and (not isinstance(value, str) or bool(value.strip())),
                    "REQUIRED_FIELDS_UNCONFIRMED",
                    422,
                )
    if key == "D01-02":
        subjects = {
            row["subject"]["value"]
            for row in data["facts"]
            .get("source_questions", {})
            .get("rows", {})
            .values()
        }
        for field_id, group in (
            ("candidates", {"수학", "과학"}),
            ("candidates_english_korean", {"영어", "국어"}),
            ("candidates_social_history", {"사회", "역사"}),
        ):
            if not subjects & group:
                links.add(field_id)
        boards = data["authored"].get("storyboards", {})
        selected = set(boards.get("order", []))
        source = set(data["facts"].get("source_questions", {}).get("order", []))
        steps = data["authored"].get("story_steps", {}).get("rows", {}).values()
        step_sources = {step.get("story_id") for step in steps}
        require(
            selected <= source and step_sources == selected,
            "REQUIRED_FIELDS_UNCONFIRMED",
            422,
        )
    return links


def merge_edit(base: dict, draft: dict, definition: dict) -> dict:
    validate(SCHEMAS["EditableBodyV2"], draft)
    body = {
        "body_format": BODY_FORMAT,
        "data": {
            "facts": base["data"]["facts"],
            "authored": draft["authored"],
            "provenance": base["data"]["provenance"],
            "authored_evidence": draft["authored_evidence"],
        },
        "layout_patch": draft["layout_patch"],
        "followups": draft["followups"],
    }
    validate_body(body, definition)
    fact_columns = {
        table_id: fact_column_ids(table)
        for table_id, (table, _) in _fact_source_tables(
            definition, body["data"]
        ).items()
    }
    for table in draft["layout_patch"]["tables"]:
        require(
            all(
                cell["column_id"] not in fact_columns.get(table["table_id"], ())
                for cell in table["custom_cells"]
            ),
            "INVALID_CONTENT",
            422,
            "서버 계산 열에는 작성 셀을 추가할 수 없습니다.",
        )
    _require_fact_source_preserved(body["layout_patch"], body["data"], definition)
    return body
