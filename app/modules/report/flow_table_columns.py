"""Expand fact-backed table columns declared by report definitions."""

from copy import deepcopy

from app.core.exceptions import require

_FORMAT_FIELDS = (
    "display_decimals",
    "fixed_decimals",
    "display_unit_label",
    "show_positive_sign",
    "thousands_separator",
)


def _row_set(value: object) -> dict:
    require(
        isinstance(value, dict)
        and isinstance(value.get("order"), list)
        and all(isinstance(row_id, str) for row_id in value["order"])
        and isinstance(value.get("rows"), dict)
        and len(value["order"]) == len(set(value["order"]))
        and set(value["order"]) == value["rows"].keys(),
        "INVALID_CONTENT",
        422,
    )
    return value


def _fact_value(row: dict, field_id: str) -> tuple[bool, object]:
    fact = row.get(field_id)
    require(
        isinstance(fact, dict)
        and fact.get("status")
        in {
            "available",
            "not_observed",
            "missing",
            "not_applicable",
            "conflict",
            "insufficient_sample",
            "rule_unconfirmed",
            "unsupported",
        }
        and "value" in fact,
        "INVALID_CONTENT",
        422,
    )
    if fact["status"] != "available":
        return False, None
    return True, fact["value"]


def expand_dynamic_columns(table_spec: dict, data: dict) -> dict:
    """Return a table spec with metadata-declared fact columns appended."""
    if "dynamic_columns" not in table_spec:
        return table_spec
    dynamic = table_spec["dynamic_columns"]
    require(isinstance(dynamic, dict), "INVALID_CONTENT", 422)

    source = dynamic.get("source", {})
    row_source = table_spec.get("row_source", {})
    require(
        isinstance(source, dict)
        and isinstance(row_source, dict)
        and source.get("origin") == "facts"
        and isinstance(source.get("field_id"), str)
        and row_source.get("origin") == "facts"
        and isinstance(row_source.get("field_id"), str)
        and isinstance(dynamic.get("title_field"), str)
        and isinstance(dynamic.get("style"), dict),
        "INVALID_CONTENT",
        422,
    )

    facts = data.get("facts")
    require(isinstance(facts, dict), "INVALID_CONTENT", 422)
    metadata = _row_set(facts.get(source["field_id"]))
    rows = _row_set(facts.get(row_source["field_id"]))
    columns = list(table_spec["columns"])
    column_ids = {column["id"] for column in columns}
    require(len(column_ids) == len(columns), "INVALID_CONTENT", 422)
    require(len(columns) + len(metadata["order"]) <= 32, "INVALID_CONTENT", 422)

    highlight = dynamic.get("highlight")
    generated = []
    for column_id in metadata["order"]:
        require(
            isinstance(column_id, str) and column_id not in column_ids,
            "INVALID_CONTENT",
            422,
        )
        metadata_row = metadata["rows"].get(column_id)
        require(isinstance(metadata_row, dict), "INVALID_CONTENT", 422)
        title_available, title = _fact_value(metadata_row, dynamic["title_field"])
        require(
            title_available and isinstance(title, str) and bool(title.strip()),
            "INVALID_CONTENT",
            422,
        )

        style = deepcopy(dynamic["style"])
        if highlight is not None:
            value_available, value = _fact_value(metadata_row, highlight["field_id"])
            if value_available:
                require(type(value) is int, "INVALID_CONTENT", 422)
                if value == highlight["equals"]:
                    style.update(highlight["style"])

        for row_id in rows["order"]:
            require(
                isinstance(rows["rows"].get(row_id), dict),
                "INVALID_CONTENT",
                422,
            )
            _fact_value(rows["rows"][row_id], column_id)

        column = {
            "id": column_id,
            "title": title,
            "role": "fact",
            "binding": {"kind": "row", "field_id": column_id},
            "style": style,
        }
        for field in _FORMAT_FIELDS:
            if field in dynamic:
                column[field] = dynamic[field]
        generated.append(column)
        column_ids.add(column_id)

    return {**table_spec, "columns": [*columns, *generated]}
