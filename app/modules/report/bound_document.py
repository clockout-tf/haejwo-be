"""등록된 문서 구조에서 역할에 맞는 화면·출력 표현을 만든다."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from re import search

from app.core.contracts import SCHEMAS, digest, validate
from app.core.exceptions import require
from app.core.template_payload import FLOW_PRINT_LAYOUT
from app.modules.report.calculations import DECIMAL_PATTERN
from app.modules.report.flow_print_layout import (
    default_style,
    fact_column_ids,
    inactive_blocks,
    numeric_block_foreground,
    project_profile,
    repeat_table_instance_id,
    rows_for_parent,
    validate_row_cell_bindings,
)
from app.modules.report.flow_table_columns import expand_dynamic_columns
from app.modules.report.numeric_display import format_numeric_value

_NUMERIC_STRING_PATTERNS = {
    DECIMAL_PATTERN.pattern,
    r"^-?\d+(\.\d+)?$",
}


def _block(spec: dict, style: dict) -> dict:
    return {
        "id": spec["id"],
        "kind": spec["kind"],
        "visibility_group": spec["visibility_group"],
        "title": spec.get("title", spec.get("label", "")),
        **(
            {"label_placement": spec["label_placement"]}
            if "label_placement" in spec
            else {}
        ),
        "text": "",
        "editable": False,
        "style": style,
        "columns": [],
        "row_ids": [],
        "cells": [],
        "points": [],
        "children": [],
        "asset_key": None,
        "evidence_ids": [],
        "edit_target": None,
        "level": spec.get("level"),
        "chart_kind": spec.get("chart_kind"),
        "x_label": spec.get("x_label", ""),
        "y_label": spec.get("y_label", ""),
        "series_labels": spec.get("y_fields", []),
        "repeat_header": spec.get("repeat_header", False),
        "required_display": spec["required_display"],
        "asset_width_pct": spec.get("width_pct"),
        "empty_policy": spec.get("empty_policy"),
    }


def _visible_bound_blocks(blocks: list[dict]) -> dict[str, dict]:
    visible = {}
    for block in blocks:
        visible[block["id"]] = block
        for item in block.get("repeat_items", ()):
            for child in item["blocks"]:
                visible[child["id"]] = child
    return visible


def _lookup(data: dict, ref: dict) -> object:
    return data[ref["origin"]].get(ref["field_id"])


def _display_date(raw: str, mode: str) -> str:
    if mode == "kst_timestamp":
        timestamp = datetime.fromisoformat(raw)
        require(timestamp.tzinfo is not None, "INVALID_CONTENT", 422)
        return timestamp.astimezone(timezone(timedelta(hours=9))).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
    if "T" in raw:
        instant = datetime.fromisoformat(raw)
        require(instant.tzinfo is not None, "INVALID_CONTENT", 422)
        instant = instant.astimezone(timezone(timedelta(hours=9)))
        if mode.startswith("inclusive_end"):
            require(instant.time() == datetime.min.time(), "INVALID_CONTENT", 422)
        day = instant.date()
    else:
        day = date.fromisoformat(raw)
    if mode.startswith("inclusive_end"):
        day -= timedelta(days=1)
    if mode.endswith("month_day_dotted"):
        return day.strftime("%m.%d")
    return day.isoformat() if mode == "inclusive_end_day" else day.strftime("%Y.%m.%d")


def _format(
    value: object,
    places: int | None = None,
    *,
    calendar_date: bool = False,
    thousands_separator: bool = False,
    show_positive_sign: bool = False,
    display_unit_label: str | None = None,
    numeric_declared: bool = False,
    minimum_integer_digits: int = 1,
    fixed_decimals: int | None = None,
    date_presentation: str | None = None,
) -> str:
    if isinstance(value, dict) and "value" in value:
        if value["status"] != "available":
            return {
                "not_observed": "미관측",
                "missing": "누락",
                "conflict": "충돌",
                "insufficient_sample": "표본 부족",
                "rule_unconfirmed": "규칙 미확정",
                "not_applicable": "해당 없음",
                "unsupported": "지원하지 않음",
            }.get(value["status"], "미확정")
        raw = value["value"]
        if raw is None or raw == "":
            return ""
        unit = value["unit"]
        if date_presentation:
            require(
                unit in {"date", "datetime"} and isinstance(raw, str),
                "INVALID_CONTENT",
                422,
            )
            try:
                return _display_date(raw, date_presentation)
            except ValueError, OverflowError:
                require(False, "INVALID_CONTENT", 422)
        if calendar_date and unit in {"date", "datetime"} and isinstance(raw, str):
            return raw.split("T", 1)[0]
        numeric = (
            isinstance(raw, (int, float, Decimal)) and not isinstance(raw, bool)
        ) or (
            numeric_declared
            or places is not None
            or thousands_separator
            or display_unit_label is not None
        )
        if unit in {"percent", "percent_point"}:
            numeric = True
        if numeric:
            try:
                raw = format_numeric_value(
                    raw,
                    display_decimals=places,
                    fixed_decimals=fixed_decimals,
                    minimum_integer_digits=minimum_integer_digits,
                    thousands_separator=thousands_separator,
                    show_positive_sign=show_positive_sign,
                )
            except ValueError:
                require(False, "INVALID_CONTENT", 422)
        if display_unit_label is not None:
            return f"{raw}{display_unit_label}"
        if unit in {"percent", "percent_point"}:
            return f"{raw}{'%' if unit == 'percent' else '%p'}"
        return str(raw)
    if value is None:
        return ""
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        return format_numeric_value(
            value,
            display_decimals=places,
            thousands_separator=thousands_separator,
        )
    if numeric_declared or places is not None or thousands_separator:
        try:
            return format_numeric_value(
                value,
                display_decimals=places,
                thousands_separator=thousands_separator,
            )
        except ValueError:
            require(False, "INVALID_CONTENT", 422)
    require(isinstance(value, (bool, str)), "INVALID_CONTENT", 422)
    return str(value)


def _schema_declares_numeric(schema: object) -> bool:
    if not isinstance(schema, dict):
        return False
    declared_type = schema.get("type")
    if declared_type in ("integer", "number") or (
        isinstance(declared_type, list)
        and any(value_type in {"integer", "number"} for value_type in declared_type)
    ):
        return True
    if schema.get("pattern") in _NUMERIC_STRING_PATTERNS:
        return True
    if any(
        _schema_declares_numeric(alternative)
        for keyword in ("anyOf", "oneOf", "allOf")
        for alternative in schema.get(keyword, [])
    ):
        return True
    if any(
        _schema_declares_numeric(property_schema)
        for property_schema in schema.get("properties", {}).values()
    ):
        return True
    return _schema_declares_numeric(schema.get("items"))


def _row_cell_schema(
    definition: dict, row_source: dict, field_id: str, row_id: str | None = None
) -> dict | None:
    schema_name = f"{row_source['origin']}_schema"
    source_schema = (
        definition.get(schema_name, {})
        .get("properties", {})
        .get(row_source["field_id"], {})
    )
    row_schemas = source_schema.get("properties", {}).get("rows", {})
    matched_row_schemas = []
    row_schema = row_schemas.get("properties", {}).get(row_id)
    if isinstance(row_schema, dict):
        matched_row_schemas.append(row_schema)
    if row_id is not None:
        matched_row_schemas.extend(
            pattern_schema
            for pattern, pattern_schema in row_schemas.get(
                "patternProperties", {}
            ).items()
            if isinstance(pattern_schema, dict) and search(pattern, row_id)
        )
    if not matched_row_schemas:
        additional_schema = row_schemas.get("additionalProperties")
        if isinstance(additional_schema, dict):
            matched_row_schemas.append(additional_schema)
    if not matched_row_schemas:
        return None
    cell_schemas = []
    for matched_row_schema in matched_row_schemas:
        direct_schema = matched_row_schema.get("properties", {}).get(field_id)
        if isinstance(direct_schema, dict):
            cell_schemas.append(direct_schema)
        cell_schemas.extend(
            pattern_schema
            for pattern, pattern_schema in matched_row_schema.get(
                "patternProperties", {}
            ).items()
            if isinstance(pattern_schema, dict) and search(pattern, field_id)
        )
    if not cell_schemas:
        return None
    return cell_schemas[0] if len(cell_schemas) == 1 else {"allOf": cell_schemas}


def _column_is_numeric(
    definition: dict,
    table_spec: dict,
    column: dict,
    row_id: str,
    field_value_types: dict[tuple[str, str], str],
) -> bool:
    binding = column.get("row_bindings", {}).get(row_id, column.get("binding"))
    if not isinstance(binding, dict):
        return False
    if binding.get("kind") == "field":
        ref = binding["ref"]
        return field_value_types.get((ref["origin"], ref["field_id"])) in {
            "decimal",
            "integer",
        }
    if binding.get("kind") == "row":
        schema = _row_cell_schema(
            definition, table_spec["row_source"], binding["field_id"], row_id
        )
        return _schema_declares_numeric(schema)
    if binding.get("kind") == "authored_overlay":
        schema = _row_cell_schema(
            definition,
            {"origin": "authored", "field_id": binding["field_id"]},
            binding["column_id"],
            row_id,
        )
        return _schema_declares_numeric(schema)
    return False


def _style_key(target: dict) -> tuple:
    return tuple(
        target.get(key)
        for key in ("kind", "block_id", "table_id", "row_id", "column_id")
    )


def _targets(
    kind: str,
    *,
    block: str | None = None,
    table: str | None = None,
    row: str | None = None,
    column: str | None = None,
) -> tuple:
    return kind, block, table, row, column


def _empty_rows(value: object) -> dict:
    if value is None:
        return {"order": [], "rows": {}}
    require(
        isinstance(value, dict) and "order" in value and "rows" in value,
        "INVALID_CONTENT",
        422,
    )
    return value


def _actual_value(value: object) -> object:
    return (
        (value["value"] if value["status"] == "available" else None)
        if isinstance(value, dict) and "value" in value
        else value
    )


def _highest_rate_styles(policy: dict, rows: dict) -> dict[str, dict]:
    """Compare locked counts before rounding. Preserve ties and exclude unknown rates."""
    if not (rule := policy.get("max_rate_background")):
        return {}
    rates = {}
    for key, row in rows.items():
        numerator = _actual_value(row.get(rule["numerator"]))
        denominator = _actual_value(row.get(rule["denominator"]))
        if type(numerator) is int and type(denominator) is int and denominator > 0:
            rates[key] = Fraction(numerator, denominator)
    maximum = max(rates.values(), default=0)
    return {
        key: {"background": rule["color"]}
        for key, value in rates.items()
        if value == maximum and maximum > 0
    }


def _positive_count_background_styles(policy: dict, rows: dict) -> dict[str, dict]:
    if not (rule := policy.get("positive_count_background")):
        return {}
    return {
        key: {"background": rule["color"]}
        for key, row in rows.items()
        if type(value := _actual_value(row.get(rule["field_id"]))) is int and value > 0
    }


def _status_background_styles(policy: dict, rows: dict) -> dict[str, dict]:
    if not (rule := policy.get("status_background")):
        return {}
    return {
        key: {"background": rule["color"]}
        for key, row in rows.items()
        if _actual_value(row.get(rule["field_id"])) == rule["equals"]
    }


def _level_background(policy: dict, row: dict, column_id: str) -> dict[str, str]:
    rule = policy.get("level_backgrounds")
    if not rule or rule["column_id"] != column_id:
        return {}
    level = _actual_value(row.get(rule["field_id"]))
    if type(level) is not int:
        return {}
    color = rule["colors"].get(str(level))
    return {"background": color} if color else {}


def _negative_foreground(column: dict, value: object, numeric: bool) -> dict[str, str]:
    color = column.get("negative_foreground")
    actual = _actual_value(value)
    if not color or not numeric or actual is None:
        return {}
    try:
        amount = Decimal(str(actual))
    except InvalidOperation:
        require(False, "INVALID_CONTENT", 422)
    require(amount.is_finite(), "INVALID_CONTENT", 422)
    return {"foreground": color} if amount < 0 else {}


def _chart_num(value: object) -> str | None:
    value = _actual_value(value)
    if value is None:
        return None
    try:
        numeric = Decimal(str(value))
    except InvalidOperation:
        require(False, "INVALID_CONTENT", 422)
    require(numeric.is_finite(), "INVALID_CONTENT", 422)
    return format(numeric, "f")


def _chart_series_labels(
    spec: dict,
    data: dict,
    field_value_types: dict[tuple[str, str], str] | None = None,
) -> list[str]:
    labels = spec.get("series_labels")
    if labels is None:
        return spec["y_fields"]
    require(len(labels) == len(spec["y_fields"]), "INVALID_CONTENT", 422)
    projected = []
    for label in labels:
        if isinstance(label, str):
            projected.append(label)
            continue
        value_type = (field_value_types or {}).get((label["origin"], label["field_id"]))
        projected.append(
            _format(
                _lookup(data, label),
                numeric_declared=value_type in {"decimal", "integer"},
            )
        )
    return projected


def _chart_points(spec: dict, row_set: dict) -> list[dict]:
    points = []
    for row_id in row_set["order"]:
        row = row_set["rows"][row_id]
        points.append(
            {
                "id": row_id,
                "x": _actual_value(row.get(spec["x_field"])),
                "ys": [_chart_num(row.get(key)) for key in spec["y_fields"]],
                "size": _chart_num(row.get(spec["size_field"])),
                "series": str(_actual_value(row[spec["series_field"]]))
                if spec["series_field"] in row
                else None,
                **(
                    {"label": _actual_value(row.get(spec["point_label_field"]))}
                    if "point_label_field" in spec
                    else {}
                ),
                **(
                    {
                        "secondary_label": _actual_value(
                            row.get(spec["secondary_point_label_field"])
                        )
                    }
                    if "secondary_point_label_field" in spec
                    else {}
                ),
                **(
                    {
                        "x_tick_priority": _actual_value(
                            row.get(spec["x_tick_priority_field"])
                        )
                    }
                    if "x_tick_priority_field" in spec
                    else {}
                ),
                **(
                    {
                        "observation_state": _actual_value(
                            row.get(spec["observation_state_field"])
                        )
                    }
                    if "observation_state_field" in spec
                    else {}
                ),
                **(
                    {
                        "observation_note": _actual_value(
                            row.get(spec["observation_note_field"])
                        )
                    }
                    if "observation_note_field" in spec
                    else {}
                ),
            }
        )
    return points


def _table_rows(spec: dict, data: dict, parent_id: str | None) -> dict:
    row_set = _empty_rows(_lookup(data, spec["row_source"]))
    if parent_id is None or not spec.get("group_by_field"):
        return row_set
    return rows_for_parent(row_set, spec["group_by_field"], parent_id)


def _table_layout(
    spec: dict, base_rows: dict, patch: dict | None
) -> tuple[list, list, dict]:
    columns = {column["id"]: column for column in spec["columns"]}
    require(len(columns) == len(spec["columns"]), "INVALID_CONTENT", 422)
    protected_fact_columns = fact_column_ids(spec)
    if patch is None:
        return list(columns.values()), base_rows["order"], {}
    added_rows = set(patch["added_row_ids"])
    require(not added_rows & base_rows["rows"].keys(), "INVALID_CONTENT", 422)
    added_columns = {}
    for column in patch["added_columns"]:
        require(
            column["id"] not in columns and column["id"] not in added_columns,
            "INVALID_CONTENT",
            422,
        )
        added_columns[column["id"]] = {
            **column,
            "role": "authored",
            "style": {},
            "binding": None,
        }
    all_columns = {**columns, **added_columns}
    row_ids = patch["row_order"]
    require(
        set(row_ids) <= base_rows["rows"].keys() | added_rows, "INVALID_CONTENT", 422
    )
    require(
        set(patch["column_order"]) <= all_columns.keys()
        and len(patch["column_order"]) <= 32,
        "INVALID_CONTENT",
        422,
    )
    for cell in patch["custom_cells"]:
        require(
            cell["row_id"] in added_rows or cell["column_id"] in added_columns,
            "INVALID_CONTENT",
            422,
        )
        require(
            not (
                spec["row_source"]["origin"] == "facts"
                and cell["row_id"] in added_rows
                and cell["column_id"] in protected_fact_columns
            ),
            "INVALID_CONTENT",
            422,
        )
        require(
            cell["row_id"] in row_ids and cell["column_id"] in patch["column_order"],
            "INVALID_CONTENT",
            422,
        )
    return (
        [all_columns[column_id] for column_id in patch["column_order"]],
        row_ids,
        {
            (cell["row_id"], cell["column_id"]): cell["authored_field_id"]
            for cell in patch["custom_cells"]
        },
    )


def _cell(
    spec: dict,
    data: dict,
    rows: dict,
    row_id: str,
    column: dict,
    custom: str | None,
    editable: bool,
    evidence_allowed: bool,
) -> tuple[object, str, dict | None, list]:
    if custom:
        return (
            data["authored"].get(custom),
            "authored",
            {"kind": "custom_cell", "field_id": custom} if editable else None,
            [],
        )
    binding = (
        column.get("row_bindings", {}).get(row_id, column["binding"])
        if row_id in rows
        else column["binding"]
    )
    if binding is None or row_id not in rows:
        return None, "authored", None, []
    if binding["kind"] == "fixed":
        return binding["text"], "fixed", None, []
    if binding["kind"] == "field":
        ref = binding["ref"]
        value = _lookup(data, ref)
        role = "fact" if ref["origin"] == "facts" else "authored"
        target = (
            {"kind": "field", "field_id": ref["field_id"]}
            if editable and role == "authored"
            else None
        )
        evidence = (
            value.get("evidence_ids", [])
            if role == "fact" and evidence_allowed and isinstance(value, dict)
            else []
        )
        return value, role, target, evidence
    if binding["kind"] == "authored_overlay":
        field_id, cell_field = binding["field_id"], binding["column_id"]
        overlay = _empty_rows(data["authored"].get(field_id))
        value = overlay["rows"].get(row_id, {}).get(cell_field)
        target = (
            {
                "kind": "row_cell",
                "field_id": field_id,
                "row_id": row_id,
                "cell_field_id": cell_field,
            }
            if editable
            else None
        )
        return value, "authored", target, []
    value = rows[row_id].get(binding["field_id"])
    if spec["row_source"]["origin"] == "facts":
        return (
            value,
            "fact",
            None,
            value.get("evidence_ids", [])
            if evidence_allowed and isinstance(value, dict)
            else [],
        )
    target = (
        {
            "kind": "row_cell",
            "field_id": spec["row_source"]["field_id"],
            "row_id": row_id,
            "cell_field_id": binding["field_id"],
        }
        if column["role"] == "authored" and editable
        else None
    )
    return value, column["role"], target, []


def _repeat_item_value(
    item: dict,
    repeat_spec: dict,
    row_id: str,
    repeat_row: dict,
    definition: dict,
    data: dict,
    field_value_types: dict[tuple[str, str], str],
    editable: bool,
) -> tuple[object, str, dict | None, list[str], bool]:
    binding = item["binding"]
    kind = binding["kind"]
    role = item["role"]
    target = None
    evidence = []
    numeric_declared = False

    if kind == "fixed":
        value = binding["text"]
    elif kind == "row":
        field_id = binding["field_id"]
        value = repeat_row.get(field_id)
        numeric_declared = _schema_declares_numeric(
            _row_cell_schema(definition, repeat_spec["row_source"], field_id, row_id)
        )
        if role == "authored" and editable:
            target = {
                "kind": "row_cell",
                "field_id": repeat_spec["row_source"]["field_id"],
                "row_id": row_id,
                "cell_field_id": field_id,
            }
        elif role == "fact" and editable and isinstance(value, dict):
            evidence = value.get("evidence_ids", [])
    elif kind == "authored_overlay":
        field_id = binding["field_id"]
        column_id = binding["column_id"]
        overlay = _empty_rows(data["authored"].get(field_id))
        value = overlay["rows"].get(row_id, {}).get(column_id)
        numeric_declared = _schema_declares_numeric(
            _row_cell_schema(
                definition,
                {"origin": "authored", "field_id": field_id},
                column_id,
                row_id,
            )
        )
        if editable:
            target = {
                "kind": "row_cell",
                "field_id": field_id,
                "row_id": row_id,
                "cell_field_id": column_id,
            }
    else:
        reference = binding["ref"]
        value = _lookup(data, reference)
        numeric_declared = field_value_types.get(
            (reference["origin"], reference["field_id"])
        ) in {"decimal", "integer"}
        if role == "authored" and editable:
            target = {"kind": "field", "field_id": reference["field_id"]}
        elif role == "fact" and editable and isinstance(value, dict):
            evidence = value.get("evidence_ids", [])

    return value, role, target, evidence, numeric_declared


def _cell_display(text: str, column: dict, value: object, row: dict) -> str:
    if not isinstance(value, dict):
        return text
    if value.get("status") == "not_applicable":
        return column.get("not_applicable_marker", text)
    if value.get("status") == "not_observed":
        return column.get("not_observed_marker", text)
    if value.get("status") != "available" or column["role"] != "fact":
        return text
    if sep := column.get("short_date_separator"):
        require(value["unit"] in {"datetime", "date"}, "INVALID_CONTENT", 422)
        try:
            day = _display_date(value["value"], "dotted_day")
        except ValueError, OverflowError:
            require(False, "INVALID_CONTENT", 422)
        return day[-5:].replace(".", sep)
    if suffix := column.get("suffix_fact_column"):
        extra = row.get(suffix)
        if extra and extra.get("status") == "available" and extra["value"]:
            return f"{text} / {extra['value']}"
    return text


def _matched_fact_cell_style(
    policy: dict, column_id: str, value: object, facts: dict
) -> dict:
    rule = policy.get("match_fact_cell_style")
    if not rule or column_id not in rule["column_ids"]:
        return {}
    expected = _actual_value(facts.get(rule["fact_field_id"]))
    actual = _actual_value(value)
    return rule["style"] if isinstance(expected, str) and actual == expected else {}


def _row_group_separators(policy: dict, rows: dict, row_ids: list[str]) -> list[dict]:
    rule = policy["row_group_rule"]
    require(
        rule["key_format"] == "year_month" and rule["group_by"] == "year",
        "INVALID_CONTENT",
        422,
    )
    previous = None
    separators = []
    for row_id in row_ids:
        value = _actual_value(rows.get(row_id, {}).get(rule["field_id"]))
        if value is None:
            previous = None
            continue
        require(
            isinstance(value, str) and search(r"^\d{4}-(0[1-9]|1[0-2])$", value),
            "INVALID_CONTENT",
            422,
        )
        year = value[:4]
        if previous is not None and year != previous:
            separators.append(
                {"row_id": row_id, "color": rule["color"], "width_pt": rule["width_pt"]}
            )
        previous = year
    return separators


def _fact_prefix(column: dict, row: dict) -> dict:
    if not (field_id := column.get("prefix_fact_column")) or not row:
        return {}
    fact = row.get(field_id)
    require(
        isinstance(fact, dict) and "status" in fact and "value" in fact,
        "INVALID_CONTENT",
        422,
    )
    return {
        "fact_prefix": {
            "text": _format(fact) + column["prefix_separator"],
            "evidence_ids": fact.get("evidence_ids", []),
        }
    }


def _section_intro(spec: dict, data: dict, order: list[str], index: int) -> list[dict]:
    rule = spec.get("section_headings")
    if not rule:
        return []
    primary = _empty_rows(data["authored"].get(rule["primary_rows"]))
    count = min(len(primary["order"]), len(order))
    if index < count:
        heading, offset, size = rule["primary_heading"], index, count
    else:
        heading, offset, size = (
            rule["following_heading"],
            index - count,
            len(order) - count,
        )
    per_section = rule["items_per_section"]
    section, remainder = divmod(offset, per_section)
    if remainder:
        return []
    total = (size + per_section - 1) // per_section
    labels = (
        ("heading", f"{heading} {section + 1}/{total}", rule["heading_style"]),
        ("caption", rule["caption"], rule["caption_style"]),
    )
    result = []
    for level, text, style in labels:
        block = _block(
            {
                "id": repeat_table_instance_id(
                    spec["id"], f"section:{level}", order[index]
                ),
                "kind": "fixed",
                "visibility_group": spec["visibility_group"],
                "required_display": True,
                "level": level,
            },
            style,
        )
        result.append({**block, "text": text, "content_role": "fixed"})
    return result


def _section_outro(spec: dict, data: dict, order: list[str], index: int) -> list[dict]:
    rule = spec.get("section_headings")
    footer = rule.get("footer") if rule else None
    if not footer:
        return []

    primary = _empty_rows(data["authored"].get(rule["primary_rows"]))
    primary_count = min(len(primary["order"]), len(order))
    if index < primary_count:
        offset, section_size = index, primary_count
    else:
        offset, section_size = index - primary_count, len(order) - primary_count

    section_end = (offset + 1) % rule["items_per_section"] == 0
    if not section_end and offset + 1 != section_size:
        return []

    block = _block(
        {
            "id": repeat_table_instance_id(spec["id"], "section:footer", order[index]),
            "kind": "fixed",
            "visibility_group": spec["visibility_group"],
            "required_display": True,
            "level": "caption",
        },
        footer["style"],
    )
    return [{**block, "text": footer["text"], "content_role": "fixed"}]


def bind(
    definition: dict,
    body: dict,
    *,
    revision_id: str,
    template_id: str,
    editable: bool,
    visible_groups: set[str] | None = None,
) -> dict:
    validate_row_cell_bindings(definition)
    spec = definition["document_spec"]
    layout, data = body["layout_patch"], body["data"]
    field_value_types = {
        (field["origin"], field["field_id"]): field["value_type"]
        for field in definition.get("fields", [])
    }
    profile = definition.get(FLOW_PRINT_LAYOUT) or {}
    # The editor needs explicit roles even on uploads without a print profile.
    # Preserve historical read-only projections and their document digests.
    include_roles = editable or bool(profile)
    source_style = default_style(profile)
    original_styles = profile.get("block_styles", {})
    blocks = {block["id"]: block for block in spec["blocks"]}
    all_groups = {group["id"] for group in spec["groups"]}
    groups = all_groups if visible_groups is None else visible_groups
    require(
        groups <= all_groups and len(blocks) == len(spec["blocks"]),
        "INVALID_CONTENT",
        422,
    )
    styles, tables = {}, {item["table_id"]: item for item in layout["tables"]}
    seen_tables = set()
    require(len(tables) == len(layout["tables"]), "INVALID_CONTENT", 422)
    for item in layout["styles"]:
        key = _style_key(item["target"])
        style = item["style"]
        require(not (styles.get(key, {}).keys() & style.keys()), "INVALID_CONTENT", 422)
        styles[key] = {**styles.get(key, {}), **style}

    # Layout bindings are checked for all blocks before projecting to an audience.
    style_targets = set()
    repeat_table_aliases = {}
    repeat_item_aliases = {}

    def get_style(key: tuple) -> dict:
        style_targets.add(key)
        return styles.get(key, {})

    def display_label(item: dict, name: str) -> str:
        ref = item.get(f"{name}_fact_id")
        if ref is None:
            return item[name]
        require(field_value_types.get(("facts", ref)) == "text", "INVALID_CONTENT", 422)
        value = data["facts"].get(ref)
        if not value or value.get("status") != "available":
            return item[name]
        return value["value"] or item[name]

    def table(
        block: dict, table_spec: dict, base_style: dict, parent_id: str | None
    ) -> None:
        table_spec = expand_dynamic_columns(table_spec, data)
        table_id = block["id"]
        source_table_id = table_spec["id"]
        source_policy = profile.get("tables", {}).get(source_table_id, {})
        seen_tables.add(table_id)
        base_rows = _table_rows(table_spec, data, parent_id)
        row_highlights = _highest_rate_styles(source_policy, base_rows["rows"])
        status_highlights = _status_background_styles(source_policy, base_rows["rows"])
        count_highlights = _positive_count_background_styles(
            source_policy, base_rows["rows"]
        )
        columns, row_ids, custom = _table_layout(
            table_spec, base_rows, tables.get(table_id)
        )

        def table_edit(target: tuple) -> dict:
            override = get_style(target)
            # A uniform padding edit supersedes asymmetric template defaults.
            if "padding_x_pt" in base_style and "padding_pt" in override:
                return {"padding_x_pt": override["padding_pt"], **override}
            return override

        table_override = table_edit(_targets("table", table=table_id))
        table_style = {**base_style, **table_override}
        block["style"] = table_style
        require(len(row_ids) * len(columns) <= 16000, "INVALID_CONTENT", 422)
        block["columns"] = [
            {"id": column["id"], "title": display_label(column, "title")}
            for column in columns
        ]
        block["row_ids"] = row_ids
        if "row_group_rule" in source_policy:
            block["row_separators"] = _row_group_separators(
                source_policy, base_rows["rows"], row_ids
            )
        for row_id in row_ids:
            row_style = table_edit(_targets("row", table=table_id, row=row_id))
            for column in columns:
                column_id = column["id"]
                value, role, target, evidence = _cell(
                    table_spec,
                    data,
                    base_rows["rows"],
                    row_id,
                    column,
                    custom.get((row_id, column_id)),
                    editable,
                    editable,
                )
                if (
                    profile
                    and row_id not in base_rows["rows"]
                    and column["role"] == "fact"
                ):
                    role = "fact"
                numeric = _column_is_numeric(
                    definition, table_spec, column, row_id, field_value_types
                )
                style = {
                    **base_style,
                    **column["style"],
                    **_negative_foreground(column, value, numeric),
                    **_matched_fact_cell_style(
                        source_policy, column_id, value, data["facts"]
                    ),
                    **row_highlights.get(row_id, {}),
                    **status_highlights.get(row_id, {}),
                    **count_highlights.get(row_id, {}),
                    **source_policy.get("cell_styles", {})
                    .get(row_id, {})
                    .get(column_id, {}),
                    **_level_background(
                        source_policy, base_rows["rows"].get(row_id, {}), column_id
                    ),
                    **(
                        {
                            "column_width_pct": source_policy["column_widths_pct"][
                                column_id
                            ]
                        }
                        if column_id in source_policy.get("column_widths_pct", {})
                        else {}
                    ),
                    **(
                        {"text_align": "center", "vertical_align": "middle"}
                        if numeric
                        else {}
                    ),
                    **table_override,
                    **table_edit(_targets("column", table=table_id, column=column_id)),
                    **row_style,
                    **table_edit(
                        _targets("cell", table=table_id, row=row_id, column=column_id)
                    ),
                }
                text = _format(
                    value,
                    column.get("display_decimals"),
                    fixed_decimals=(
                        column.get("fixed_decimals_by_unit", {}).get(
                            value.get("unit"), column.get("fixed_decimals")
                        )
                        if numeric and isinstance(value, dict)
                        else None
                    ),
                    calendar_date=bool(profile),
                    display_unit_label=column.get(
                        "display_unit_label",
                        (
                            "분"
                            if role == "fact"
                            and isinstance(value, dict)
                            and value.get("unit") == "minute"
                            and profile
                            else None
                        ),
                    ),
                    thousands_separator=column.get("thousands_separator", False),
                    numeric_declared=numeric,
                    show_positive_sign=column.get("show_positive_sign", False),
                )
                block["cells"].append(
                    {
                        "row_id": row_id,
                        "column_id": column_id,
                        "text": _cell_display(
                            text, column, value, base_rows["rows"].get(row_id, {})
                        ),
                        "role": role,
                        "editable": target is not None,
                        "edit_target": target,
                        "style": style,
                        "evidence_ids": evidence,
                        **_fact_prefix(column, base_rows["rows"].get(row_id, {})),
                    }
                )

    def render(block_spec: dict) -> dict:
        block_id = block_spec["id"]
        foreground = numeric_block_foreground(profile, block_id, data["facts"])
        style = {
            **source_style,
            **spec["default_style"],
            **original_styles.get(block_id, {}),
            **block_spec["style"],
            **({"foreground": foreground} if foreground is not None else {}),
            **get_style(_targets("block", block=block_id)),
        }
        result = _block(block_spec, style)
        kind = block_spec["kind"]
        if kind == "fixed":
            result["text"] = block_spec["text"]
            if include_roles:
                result["content_role"] = "fixed"
        elif kind == "field":
            ref = block_spec["binding"]
            value = _lookup(data, ref)
            if include_roles:
                result["content_role"] = (
                    "authored" if ref["origin"] == "authored" else "fact"
                )
            result["text"] = _format(
                value,
                block_spec.get("display_decimals"),
                calendar_date=bool(profile) and not block_spec.get("display_time"),
                minimum_integer_digits=block_spec.get("minimum_integer_digits", 1),
                fixed_decimals=block_spec.get("fixed_decimals"),
                date_presentation=block_spec.get("date_presentation"),
                display_unit_label=block_spec.get("display_unit_label"),
                thousands_separator=block_spec.get("thousands_separator", False),
                show_positive_sign=block_spec.get("show_positive_sign", False),
                numeric_declared=field_value_types.get((ref["origin"], ref["field_id"]))
                in {"decimal", "integer"},
            )
            if editable and ref["origin"] == "authored":
                result["edit_target"] = {"kind": "field", "field_id": ref["field_id"]}
                result["editable"] = True
                result["evidence_ids"] = data["authored_evidence"].get(
                    ref["field_id"], []
                )
            elif editable and isinstance(value, dict):
                result["evidence_ids"] = value.get("evidence_ids", [])
        elif kind == "image":
            result.update(asset_key=block_spec["asset_key"], text=block_spec["alt"])
        elif kind == "table":
            table(result, block_spec, style, None)
        elif kind == "chart":
            if "y_label_fact_id" in block_spec:
                result["y_label"] = display_label(block_spec, "y_label")
            result["series_labels"] = _chart_series_labels(
                block_spec, data, field_value_types
            )
            row_set = _empty_rows(_lookup(data, block_spec["row_source"]))
            result["points"] = _chart_points(block_spec, row_set)
        elif kind == "repeat":
            row_set = _empty_rows(_lookup(data, block_spec["row_source"]))
            for index, row_id in enumerate(row_set["order"]):
                repeat_row = row_set["rows"][row_id]
                repeat_item_blocks = _section_intro(
                    block_spec, data, row_set["order"], index
                )
                for item in block_spec["item_blocks"]:
                    child_id = repeat_table_instance_id(block_id, item["id"], row_id)
                    conditional_style = {}
                    if condition := item.get("style_when"):
                        require(
                            block_spec["row_source"]["origin"] == "facts",
                            "INVALID_CONTENT",
                            422,
                        )
                        fact = repeat_row.get(condition["fact_field_id"])
                        require(
                            isinstance(fact, dict)
                            and "status" in fact
                            and "value" in fact,
                            "INVALID_CONTENT",
                            422,
                        )
                        if _actual_value(fact) == condition["equals"]:
                            conditional_style = condition["style"]
                    child_style = {
                        **style,
                        **item.get("style", {}),
                        **original_styles.get(item["id"], {}),
                        **conditional_style,
                        **get_style(_targets("block", block=child_id)),
                    }
                    child = _block(
                        {
                            **item,
                            "id": child_id,
                            "visibility_group": result["visibility_group"],
                            "kind": {
                                "child_table": "table",
                                "child_chart": "chart",
                            }.get(item["kind"], "field"),
                            "required_display": result["required_display"],
                        },
                        child_style,
                    )
                    if item["kind"] == "child_table":
                        table(
                            child,
                            {**item, "group_by_field": item["parent_field_id"]},
                            child_style,
                            row_id,
                        )
                        repeat_table_aliases[child_id] = item["id"]
                        if editable:
                            child["repeat_block_id"] = block_id
                    elif item["kind"] == "child_chart":
                        if "y_label_fact_id" in item:
                            child["y_label"] = display_label(item, "y_label")
                        child["content_role"] = "fact"
                        child["editable"] = False
                        child["edit_target"] = None
                        child["series_labels"] = _chart_series_labels(
                            item, data, field_value_types
                        )
                        child_rows = rows_for_parent(
                            _empty_rows(_lookup(data, item["row_source"])),
                            item["parent_field_id"],
                            row_id,
                        )
                        child["points"] = _chart_points(item, child_rows)
                    else:
                        if "binding" in item:
                            value, role, target, evidence, numeric_declared = (
                                _repeat_item_value(
                                    item,
                                    block_spec,
                                    row_id,
                                    repeat_row,
                                    definition,
                                    data,
                                    field_value_types,
                                    editable,
                                )
                            )
                            child["content_role"] = role
                            child["edit_target"] = target
                            child["editable"] = target is not None
                            child["evidence_ids"] = evidence
                            child["text"] = _format(
                                value,
                                item.get("display_decimals"),
                                thousands_separator=item.get(
                                    "thousands_separator", False
                                ),
                                numeric_declared=numeric_declared,
                            )
                        else:
                            value = repeat_row.get(item["field_id"])
                            if editable:
                                child["content_role"] = (
                                    "authored"
                                    if block_spec["row_source"]["origin"] == "authored"
                                    else "fact"
                                )
                            child["text"] = _format(
                                value,
                                numeric_declared=_schema_declares_numeric(
                                    _row_cell_schema(
                                        definition,
                                        block_spec["row_source"],
                                        item["field_id"],
                                        row_id,
                                    )
                                ),
                            )
                            if (
                                editable
                                and block_spec["row_source"]["origin"] == "authored"
                            ):
                                child["edit_target"] = {
                                    "kind": "row_cell",
                                    "field_id": block_spec["row_source"]["field_id"],
                                    "row_id": row_id,
                                    "cell_field_id": item["field_id"],
                                }
                                child["editable"] = True
                    if "inline_separator" in item:
                        require(
                            bool(repeat_item_blocks)
                            and repeat_item_blocks[-1]["kind"] == "field",
                            "INVALID_CONTENT",
                            422,
                        )
                        child["inline_separator"] = item["inline_separator"]
                    child["source_block_id"] = item["id"]
                    repeat_item_aliases[child_id] = item["id"]
                    repeat_item_blocks.append(child)
                repeat_item_blocks.extend(
                    _section_outro(block_spec, data, row_set["order"], index)
                )
                result.setdefault("repeat_items", []).append(
                    {"id": row_id, "blocks": repeat_item_blocks}
                )
        return result

    order = layout["block_order"] or list(blocks)
    require(set(order) == blocks.keys(), "INVALID_CONTENT", 422)
    rendered = [render(blocks[key]) for key in order]
    require(
        tables.keys() <= seen_tables and styles.keys() <= style_targets,
        "INVALID_CONTENT",
        422,
    )
    hidden = set(layout["hidden_block_ids"]) | inactive_blocks(
        definition, data["facts"]
    )
    visible_blocks = [
        block
        for block in rendered
        if block["id"] not in hidden and block["visibility_group"] in groups
    ]
    document = {
        "template_version_id": template_id,
        "revision_id": revision_id,
        "page": spec["page"],
        "audience_key": "editor" if editable else "view_" + digest(sorted(groups)),
        "blocks": visible_blocks,
        "groups": [group for group in spec["groups"] if group["id"] in groups],
    }
    if profile:
        document["print_layout"] = project_profile(
            profile,
            visible_blocks,
            ordered=bool(
                layout["block_order"] and layout["block_order"] != list(blocks)
            ),
            repeat_table_aliases=repeat_table_aliases,
            repeat_item_aliases=repeat_item_aliases,
        )
    if profile:
        projected = document["print_layout"]
        by_id = _visible_bound_blocks(visible_blocks)
        for block_id, policy_value in list(projected.get("charts", {}).items()):
            source_block_id = repeat_item_aliases.get(block_id, block_id)
            original = profile.get("charts", {}).get(source_block_id, {})
            policy = dict(policy_value)
            projected["charts"][block_id] = policy
            if boolean_fact_id := policy.pop("zero_line_binding", None):
                availability = data["facts"].get(boolean_fact_id)
                require(
                    isinstance(availability, dict)
                    and availability.get("status") == "available"
                    and type(availability.get("value")) is bool,
                    "INVALID_CONTENT",
                    422,
                    "기준선 표시 조건은 확인된 읽기 전용 불리언 사실이어야 합니다.",
                )
                if not availability["value"]:
                    policy.pop("zero_line", None)
            if "subtitle_fact_id" in policy:
                policy["subtitle"] = display_label(policy, "subtitle")
            if sign_colors := policy.pop("value_sign_colors", None):
                selected = {}
                for point in by_id[block_id]["points"]:
                    value = point["ys"][0]
                    if value is not None:
                        number = Decimal(str(value))
                        sign = (
                            "positive"
                            if number > 0
                            else "negative"
                            if number < 0
                            else "zero"
                        )
                        if color := sign_colors.get(sign):
                            selected[point["id"]] = color
                policy["point_colors"] = {**selected, **policy.get("point_colors", {})}
            if selection := policy.pop("selected_rows_binding", None):
                rows = data["facts"][selection["field_id"]]["rows"]
                selected = {}
                marker = selection.get("marker")
                for point in by_id[block_id]["points"]:
                    direction = rows.get(point["id"], {}).get(
                        selection["direction_field"], {}
                    )
                    if direction.get("status") == "available":
                        color = selection["colors"].get(direction["value"])
                        if color is None and (
                            marker or selection.get("unmatched_policy") == "preserve"
                        ):
                            continue
                        require(color is not None, "INVALID_CONTENT", 422)
                        selected[point["id"]] = color
                if marker:
                    policy["point_markers"] = {
                        key: {
                            "series_index": marker["series_index"],
                            "radius_pt": marker["radius_pt"],
                            "color": color,
                        }
                        for key, color in selected.items()
                    }
                    if marker.get("legend_label"):
                        policy["point_marker_legend"] = {
                            "label": marker["legend_label"],
                            "radius_pt": marker.get(
                                "legend_radius_pt", marker["radius_pt"]
                            ),
                            "color": next(iter(selection["colors"].values())),
                        }
                else:
                    policy["point_colors"] = {
                        **policy.get("point_colors", {}),
                        **selected,
                    }
            reference = original.get("y_reference_binding")
            if reference is None:
                continue
            policy.pop("y_reference_binding", None)
            value = _chart_num(data["facts"].get(reference["field_id"]))
            if value is None:
                require(
                    not any(
                        point["ys"][0] is not None
                        for point in by_id[block_id]["points"]
                    ),
                    "INVALID_CONTENT",
                    422,
                    "차트 기준값이 누락되었습니다.",
                )
            else:
                line = {"value": float(value)}
                for key in ("label", "style"):
                    if key in reference:
                        line[key] = reference[key]
                policy["y_reference_lines"] = [
                    *policy.get("y_reference_lines", []),
                    line,
                ]
            projected["charts"][block_id] = policy
            if "subtitle_fact_id" in policy:
                policy["subtitle"] = display_label(policy, "subtitle")
    document["document_digest"] = digest(document)
    validate(SCHEMAS["BoundDocument"], document)
    return document
