"""Build the first editable table layout from verified public report facts."""

from app.core.contracts import digest
from app.core.exceptions import require
from app.modules.report.flow_body import empty_layout


def assemble_initial_layout(definition: dict, mapping: dict, facts: dict) -> dict:
    tables = _layout_rules(definition, mapping)
    if not tables:
        return empty_layout()
    blocks = {block["id"]: block for block in definition["document_spec"]["blocks"]}
    return {
        **empty_layout(),
        "tables": [
            _comparison_columns(blocks[table["table_id"]], table, facts)
            for table in tables
        ],
    }


def _layout_rules(definition: dict, mapping: dict) -> list[dict]:
    properties = definition["authored_schema"]["properties"]
    for variant in mapping.get("initial_layout_variants", []):
        if set(variant["requires_authored_fields"]) <= properties.keys():
            return variant["tables"]
    return mapping.get("initial_layout", {}).get("tables", [])


def seed_source_authored_rows(mapping: dict, facts: dict, authored: dict) -> None:
    """Seed user-editable aliases from immutable source rows on generation only."""
    for field_id, rule in mapping.get("source_authored_rows", {}).items():
        if field_id not in authored:
            continue
        source = facts[rule["source"]]
        existing = authored[field_id]
        require(
            isinstance(existing, dict)
            and set(existing.get("rows", {})) <= set(source["order"]),
            "INVALID_CONTENT",
            422,
        )
        rows = {}
        for row_id in source["order"]:
            prior = existing.get("rows", {}).get(row_id, {})
            rows[row_id] = {
                target: prior.get(target) or source["rows"][row_id][name]["value"]
                for target, name in rule["columns"].items()
            }
        authored[field_id] = {"order": list(source["order"]), "rows": rows}


def _comparison_columns(block: dict, rule: dict, facts: dict) -> dict:
    records = facts[rule["column_source"]]
    rows = facts[block["row_source"]["field_id"]]["order"]
    if "row_order" in rule:
        require(rows == rule["row_order"], "INVALID_CONTENT", 422)
    base_columns = [column["id"] for column in block["columns"]]
    require(
        len(base_columns) + len(records["order"]) <= 32,
        "INVALID_CONTENT",
        422,
        "비교표는 기업과 비교 항목을 포함해 최대 32개의 열을 지원합니다.",
    )
    columns = [
        *rule.get("leading_columns", []),
        *[
            {
                "id": rule.get("column_prefix", "peer_") + digest(company_id),
                "title": records["rows"][company_id][rule["column_title"]]["value"],
            }
            for company_id in records["order"]
        ],
    ]
    require(len(base_columns) + len(columns) <= 32, "INVALID_CONTENT", 422)
    return {
        "table_id": block["id"],
        "row_order": list(rows),
        "column_order": base_columns + [column["id"] for column in columns],
        "added_row_ids": [],
        "added_columns": columns,
        "custom_cells": [
            {
                "row_id": row_id,
                "column_id": column["id"],
                "authored_field_id": f"{column['id']}_{row_id}",
            }
            for row_id in rows
            for column in columns
        ],
    }


def initial_writing_cells(definition: dict, facts: dict) -> list[dict]:
    """Only expose registered, source-backed custom cells to the writer."""
    if (
        definition.get("owner") != {"kind": "public"}
        or definition.get("template_key") != "D04-04"
        or not facts
        or not any(
            field["origin"] == "authored" and field["required_for_completion"]
            for field in definition["fields"]
        )
    ):
        return []
    from .calculation import definition_binding

    mapping = definition_binding(definition["template_key"])
    layout = assemble_initial_layout(definition, mapping, facts)
    fields = []
    rules = {rule["table_id"]: rule for rule in _layout_rules(definition, mapping)}
    blocks = {block["id"]: block for block in definition["document_spec"]["blocks"]}
    for table in layout["tables"]:
        titles = {column["id"]: column["title"] for column in table["added_columns"]}
        for cell in table["custom_cells"]:
            rule = rules[table["table_id"]]
            source_field = blocks[table["table_id"]]["row_source"]["field_id"]
            topic = facts[source_field]["rows"][cell["row_id"]][
                rule.get("row_title", "attribute")
            ]["value"]
            meaning = (
                f"{topic} · {titles[cell['column_id']]}"
                if rule.get("row_title")
                else f"{titles[cell['column_id']]} · {topic}"
            )
            fields.append(
                {
                    "origin": "authored",
                    "field_id": cell["authored_field_id"],
                    "meaning": meaning,
                    "value_type": "text",
                    "unit": "none",
                    "required_for_completion": True,
                }
            )
    return fields
