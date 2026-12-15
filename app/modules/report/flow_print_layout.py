"""Check the original layout against stable bindings and project audience-safe style."""

from copy import deepcopy
from decimal import Decimal, InvalidOperation
from math import isfinite
from re import search

from app.core.contracts import SCHEMAS, digest, validate
from app.core.exceptions import require
from app.core.template_payload import FLOW_PRINT_LAYOUT


def repeat_table_instance_id(
    repeat_block_id: str, child_table_id: str, parent_row_id: str
) -> str:
    return "r_" + digest([repeat_block_id, child_table_id, parent_row_id])


def rows_for_parent(row_set: dict, parent_field_id: str, parent_row_id: str) -> dict:
    def belongs_to_parent(row: dict) -> bool:
        value = row.get(parent_field_id)
        if isinstance(value, dict) and "value" in value:
            value = value["value"] if value.get("status") == "available" else None
        return value == parent_row_id

    rows = {
        row_id: row for row_id, row in row_set["rows"].items() if belongs_to_parent(row)
    }
    return {
        "order": [row_id for row_id in row_set["order"] if row_id in rows],
        "rows": rows,
    }


def _chart_blocks(blocks: list[dict]) -> list[dict]:
    charts = [block for block in blocks if block["kind"] == "chart"]
    charts.extend(
        item
        for block in blocks
        if block["kind"] == "repeat"
        for item in block["item_blocks"]
        if item["kind"] == "child_chart"
    )
    return charts


def default_style(profile: dict) -> dict:
    theme = profile.get("theme", {})
    return {
        style_key: theme[key]
        for key, style_key in (
            ("foreground", "foreground"),
            ("default_font_size_pt", "font_size_pt"),
            ("body_line_height", "line_height"),
        )
        if key in theme
    }


def validate_chart_series_labels(definition: dict) -> None:
    definition_fields = {
        origin: set(definition.get(schema_key, {}).get("properties", {}))
        for origin, schema_key in (
            ("facts", "facts_schema"),
            ("authored", "authored_schema"),
        )
    }
    for block in _chart_blocks(definition["document_spec"]["blocks"]):
        if "series_labels" not in block:
            continue
        labels = block["series_labels"]
        require(len(labels) == len(block["y_fields"]), "INVALID_CONTENT", 422)
        for label in labels:
            if isinstance(label, str):
                continue
            require(
                label["origin"] in definition_fields
                and label["field_id"] in definition_fields[label["origin"]],
                "INVALID_CONTENT",
                422,
            )


def validate_chart_reference_bindings(definition: dict) -> None:
    chart_policies = definition.get(FLOW_PRINT_LAYOUT, {}).get("charts", {})
    boolean_facts = {
        field["field_id"]
        for field in definition.get("fields", [])
        if field["origin"] == "facts" and field["value_type"] == "boolean"
    }
    for condition in definition.get(FLOW_PRINT_LAYOUT, {}).get(
        "conditional_visibility", []
    ):
        require(condition["field_id"] in boolean_facts, "INVALID_CONTENT", 422)
    numeric_facts = {
        field["field_id"]
        for field in definition.get("fields", [])
        if field["origin"] == "facts" and field["value_type"] in {"decimal", "integer"}
    }
    for rule in (
        definition.get(FLOW_PRINT_LAYOUT, {}).get("block_value_colors", {}).values()
    ):
        require(rule["field_id"] in numeric_facts, "INVALID_CONTENT", 422)
    for condition in definition.get(FLOW_PRINT_LAYOUT, {}).get(
        "conditional_groups", []
    ):
        require(
            {condition["sample_field"], condition["matches_field"]} <= numeric_facts,
            "INVALID_CONTENT",
            422,
        )
    for policy in chart_policies.values():
        if "zero_line_binding" in policy:
            require(
                policy["zero_line_binding"] in boolean_facts and "zero_line" in policy,
                "INVALID_CONTENT",
                422,
            )
        if selection := policy.get("selected_rows_binding"):
            fields = definition["facts_schema"]["properties"]
            rows = (
                fields.get(selection["field_id"], {})
                .get("properties", {})
                .get("rows", {})
            )
            patterns = rows.get("patternProperties", {})
            require(
                bool(patterns)
                and all(
                    selection["direction_field"] in item["properties"]
                    for item in patterns.values()
                ),
                "INVALID_CONTENT",
                422,
            )
        if reference := policy.get("y_reference_binding"):
            require(reference["field_id"] in numeric_facts, "INVALID_CONTENT", 422)


def validate_row_cell_bindings(definition: dict) -> None:
    validate_chart_reference_bindings(definition)
    declared_fields = {
        origin: set(definition.get(schema_key, {}).get("properties", {}))
        for origin, schema_key in (
            ("facts", "facts_schema"),
            ("authored", "authored_schema"),
        )
    }
    blocks = definition["document_spec"]["blocks"]
    tables = [block for block in blocks if block["kind"] == "table"]
    tables.extend(
        item
        for block in blocks
        if block["kind"] == "repeat"
        for item in block["item_blocks"]
        if item["kind"] == "child_table"
    )
    policies = definition.get(FLOW_PRINT_LAYOUT, {}).get("tables", {})
    for table in tables:
        for column in table["columns"]:
            if prefix_field := column.get("prefix_fact_column"):
                source = table["row_source"]
                require(
                    source["origin"] == "facts"
                    and column["role"] == "authored"
                    and isinstance(column.get("binding"), dict)
                    and column["binding"].get("kind") == "authored_overlay"
                    and isinstance(column.get("prefix_separator"), str)
                    and _row_cell_is_declared(definition, source, prefix_field)
                    and _row_cell_is_text(definition, source, prefix_field),
                    "INVALID_CONTENT",
                    422,
                    "작성 셀의 접두부는 같은 행에 선언된 잠긴 텍스트 사실이어야 합니다.",
                )
        if matching := policies.get(table["id"], {}).get("match_fact_cell_style"):
            source = table["row_source"]
            selected_columns = set(matching["column_ids"])
            columns = [
                column
                for column in table["columns"]
                if column["id"] in selected_columns
            ]
            require(
                source["origin"] == "facts"
                and len(columns) == len(selected_columns)
                and any(
                    field["field_id"] == matching["fact_field_id"]
                    and field["origin"] == "facts"
                    and field["value_type"] == "text"
                    for field in definition["fields"]
                )
                and all(
                    column["role"] == "fact"
                    and column["binding"]["kind"] == "row"
                    and _row_cell_is_text(
                        definition, source, column["binding"]["field_id"]
                    )
                    for column in columns
                ),
                "INVALID_CONTENT",
                422,
            )
        if grouping := policies.get(table["id"], {}).get("row_group_rule"):
            source = table["row_source"]
            require(
                source["origin"] == "facts"
                and _row_cell_is_declared(definition, source, grouping["field_id"])
                and _row_cell_is_text(definition, source, grouping["field_id"]),
                "INVALID_CONTENT",
                422,
            )
        if highlight := policies.get(table["id"], {}).get("positive_count_background"):
            source = table["row_source"]
            schemas = _row_cell_schemas(definition, source, highlight["field_id"])
            require(
                source["origin"] == "facts"
                and bool(schemas)
                and all(
                    schema.get("properties", {}).get("unit", {}).get("const") == "count"
                    and _schema_json_types(
                        schema.get("properties", {}).get("value", {})
                    )
                    <= {"integer", "null"}
                    and "integer"
                    in _schema_json_types(schema.get("properties", {}).get("value", {}))
                    for schema in schemas
                ),
                "INVALID_CONTENT",
                422,
            )
        if highlight := policies.get(table["id"], {}).get("status_background"):
            source = table["row_source"]
            require(
                source["origin"] == "facts"
                and _row_cell_is_declared(definition, source, highlight["field_id"]),
                "INVALID_CONTENT",
                422,
            )
        if highlight := policies.get(table["id"], {}).get("max_rate_background"):
            source = table["row_source"]
            require(
                source["origin"] == "facts"
                and all(
                    _row_cell_is_declared(definition, source, highlight[field])
                    for field in ("numerator", "denominator")
                ),
                "INVALID_CONTENT",
                422,
            )
        rule = policies.get(table["id"], {}).get("level_backgrounds")
        if rule:
            require(
                _row_cell_is_declared(
                    definition, table["row_source"], rule["field_id"]
                ),
                "INVALID_CONTENT",
                422,
            )
        for column in table["columns"]:
            bindings = [column["binding"], *column.get("row_bindings", {}).values()]
            for binding in bindings:
                if binding["kind"] == "authored_overlay":
                    overlay_source = {
                        "origin": "authored",
                        "field_id": binding["field_id"],
                    }
                    require(
                        column.get("role") == "authored"
                        and binding["field_id"] in declared_fields["authored"]
                        and _row_cell_is_declared(
                            definition, overlay_source, binding["column_id"]
                        ),
                        "INVALID_CONTENT",
                        422,
                    )
                    continue
                if binding["kind"] != "field":
                    continue
                reference = binding["ref"]
                require(
                    reference["origin"] in declared_fields
                    and reference["field_id"] in declared_fields[reference["origin"]],
                    "INVALID_CONTENT",
                    422,
                )
    chart_policies = definition.get(FLOW_PRINT_LAYOUT, {}).get("charts", {})
    child_charts = [
        item
        for block in blocks
        if block["kind"] == "repeat"
        for item in block["item_blocks"]
        if item["kind"] == "child_chart"
    ]
    for repeat in (block for block in blocks if block["kind"] == "repeat"):
        for chart in repeat["item_blocks"]:
            if chart["kind"] != "child_chart":
                continue
            require(
                repeat["row_source"]["origin"] == "facts"
                and chart["row_source"]["origin"] == "facts"
                and _row_cell_is_declared(
                    definition, chart["row_source"], chart["parent_field_id"]
                )
                and _row_cell_is_text(
                    definition, chart["row_source"], chart["parent_field_id"]
                ),
                "INVALID_CONTENT",
                422,
                "반복 차트는 선언된 잠금 텍스트 부모 키와 사실 행만 참조해야 합니다.",
            )
            chart_fields = [chart["x_field"], *chart["y_fields"]]
            chart_fields.extend(
                field_id
                for field_id in (chart.get("size_field"), chart.get("series_field"))
                if field_id is not None
            )
            require(
                all(
                    _row_cell_is_declared(definition, chart["row_source"], field_id)
                    for field_id in chart_fields
                ),
                "INVALID_CONTENT",
                422,
            )
    for chart in [block for block in blocks if block["kind"] == "chart"] + child_charts:
        policy = chart_policies.get(chart["id"], {})
        render_mode = policy.get("render_mode", chart["chart_kind"])
        if "point_label_field" in chart:
            point_label_field = chart["point_label_field"]
            interval_labels = (
                chart["chart_kind"] == "interval"
                and render_mode == "interval"
                and len(chart.get("y_fields", ())) == 3
            )
            horizontal_interval_labels = (
                chart["chart_kind"] == "interval"
                and render_mode == "horizontal_interval"
                and len(chart.get("y_fields", ())) == 3
            )
            horizontal_labels = (
                render_mode in {"horizontal_bar", "magnitude_track"}
                and chart["chart_kind"] in {"bar", "inline_bars"}
                and len(chart.get("y_fields", ())) == 1
            )
            line_labels = (
                render_mode == "line"
                and chart["chart_kind"] == "line"
                and len(chart.get("y_fields", ())) == 1
            )
            vertical_bar_labels = (
                render_mode == "bar"
                and chart["chart_kind"] == "bar"
                and len(chart.get("y_fields", ())) == 1
            )
            inline_labels = (
                render_mode == "inline_bars"
                and chart["chart_kind"] == "inline_bars"
                and chart["row_source"]["origin"] == "facts"
                and bool(chart.get("y_fields"))
            )
            require(
                isinstance(point_label_field, str)
                and _row_cell_is_declared(
                    definition, chart["row_source"], point_label_field
                )
                and _row_cell_is_text(
                    definition, chart["row_source"], point_label_field
                )
                and (
                    interval_labels
                    or horizontal_interval_labels
                    or horizontal_labels
                    or line_labels
                    or vertical_bar_labels
                    or inline_labels
                ),
                "INVALID_CONTENT",
                422,
                "포인트 레이블은 차트 행에 선언된 텍스트 필드여야 합니다.",
            )
        if secondary_label := chart.get("secondary_point_label_field"):
            require(
                chart["chart_kind"] in {"bar", "inline_bars"}
                and (
                    (
                        render_mode in {"horizontal_bar", "magnitude_track"}
                        and len(chart.get("y_fields", ())) == 1
                    )
                    or (
                        render_mode == "inline_bars"
                        and chart["chart_kind"] == "inline_bars"
                        and bool(chart.get("y_fields"))
                        and "point_label_field" in chart
                    )
                )
                and chart["row_source"]["origin"] == "facts"
                and _row_cell_is_declared(
                    definition, chart["row_source"], secondary_label
                )
                and _row_cell_is_text(definition, chart["row_source"], secondary_label),
                "INVALID_CONTENT",
                422,
                "보조 값 라벨은 가로 막대의 같은 행에 선언된 잠긴 텍스트 사실이어야 합니다.",
            )
        for axis_name, axis_policy in policy.get("axis_contract", {}).items():
            if axis_policy.get("range_kind") != "percentage":
                continue
            fields = (
                chart["y_fields"]
                if axis_name == "y"
                or render_mode in {"horizontal_bar", "magnitude_track"}
                else [chart["x_field"]]
            )
            schemas = [
                schema
                for field in fields
                for schema in _row_cell_schemas(definition, chart["row_source"], field)
            ]
            require(
                chart["row_source"]["origin"] == "facts"
                and bool(schemas)
                and all(
                    schema.get("properties", {}).get("unit", {}).get("const")
                    == "percent"
                    for schema in schemas
                ),
                "INVALID_CONTENT",
                422,
                "백분율 전체 범위는 명시된 percent 단위의 읽기 전용 수치에만 적용합니다.",
            )
        if "x_tick_priority_field" in chart:
            priority_field = chart["x_tick_priority_field"]
            cell_schemas = _row_cell_schemas(
                definition, chart["row_source"], priority_field
            )
            cell_types = [
                _schema_json_types(schema.get("properties", {}).get("value", schema))
                for schema in cell_schemas
            ]
            require(
                chart["chart_kind"] in {"line", "bar", "stacked_bar"}
                and render_mode in {"line", "bar", "stacked_bar"}
                and chart["row_source"]["origin"] == "facts"
                and _row_cell_is_declared(
                    definition, chart["row_source"], priority_field
                )
                and bool(cell_types)
                and all(
                    "boolean" in types and types <= {"boolean", "null"}
                    for types in cell_types
                ),
                "INVALID_CONTENT",
                422,
                "유지할 X축 눈금은 같은 행에 선언된 잠긴 불리언 사실이어야 합니다.",
            )
        if "observation_state_field" in chart:
            state_field = chart["observation_state_field"]
            require(
                chart["chart_kind"] in {"line", "bar", "stacked_bar"}
                and render_mode in {"line", "bar", "stacked_bar"}
                and isinstance(state_field, str)
                and _row_cell_is_declared(definition, chart["row_source"], state_field)
                and _row_cell_is_text(definition, chart["row_source"], state_field),
                "INVALID_CONTENT",
                422,
                "관측 상태는 시계열 선·막대 차트 행에 선언된 텍스트 필드여야 합니다.",
            )
        if "observation_note_field" in chart:
            note_field = chart["observation_note_field"]
            partial_style = policy.get("partial_observation_style")
            require(
                chart["chart_kind"] == "line"
                and render_mode == "line"
                and isinstance(note_field, str)
                and _row_cell_is_declared(definition, chart["row_source"], note_field)
                and _row_cell_is_text(definition, chart["row_source"], note_field)
                and isinstance(chart.get("observation_state_field"), str)
                and partial_style is not None
                and "foreground" in partial_style
                and "font_size_pt" in partial_style,
                "INVALID_CONTENT",
                422,
                "관측 메모는 부분 관측 선 차트의 선언된 텍스트 행 필드여야 합니다.",
            )
        value_label_position = policy.get("value_label_position")
        require(
            value_label_position is None
            or (
                value_label_position in {"column", "bar_end"}
                and render_mode in {"horizontal_bar", "magnitude_track"}
                and chart["chart_kind"] in {"bar", "inline_bars"}
            ),
            "INVALID_CONTENT",
            422,
        )
    for block in blocks:
        if block["kind"] != "repeat":
            continue
        row_source = block["row_source"]
        for item in block["item_blocks"]:
            if item["kind"] != "field":
                continue
            if condition := item.get("style_when"):
                require(
                    row_source["origin"] == "facts"
                    and _row_cell_is_declared(
                        definition, row_source, condition["fact_field_id"]
                    ),
                    "INVALID_CONTENT",
                    422,
                )
            binding = item.get("binding")
            if binding is None:
                require(
                    _row_cell_is_declared(
                        definition, row_source, item.get("field_id", "")
                    ),
                    "INVALID_CONTENT",
                    422,
                )
                continue
            require(
                binding.get("kind") in {"row", "authored_overlay", "fixed", "field"},
                "INVALID_CONTENT",
                422,
            )
            role = item.get("role")
            if binding["kind"] == "row":
                expected_role = {
                    "facts": "fact",
                    "authored": "authored",
                }.get(row_source["origin"])
                require(
                    role == expected_role
                    and _row_cell_is_declared(
                        definition, row_source, binding["field_id"]
                    ),
                    "INVALID_CONTENT",
                    422,
                )
            elif binding["kind"] == "authored_overlay":
                overlay_source = {
                    "origin": "authored",
                    "field_id": binding["field_id"],
                }
                require(
                    role == "authored"
                    and binding["field_id"] in declared_fields["authored"]
                    and _row_cell_is_declared(
                        definition, overlay_source, binding["column_id"]
                    ),
                    "INVALID_CONTENT",
                    422,
                )
            elif binding["kind"] == "fixed":
                require(role == "fixed", "INVALID_CONTENT", 422)
            else:
                reference = binding["ref"]
                expected_role = {
                    "facts": "fact",
                    "authored": "authored",
                }.get(reference["origin"])
                require(
                    role == expected_role
                    and reference["origin"] in declared_fields
                    and reference["field_id"] in declared_fields[reference["origin"]],
                    "INVALID_CONTENT",
                    422,
                )


def _row_cell_is_declared(definition: dict, source: dict, field_id: str) -> bool:
    schema_name = f"{source['origin']}_schema"
    row_set_schema = (
        definition.get(schema_name, {})
        .get("properties", {})
        .get(source["field_id"], {})
        .get("properties", {})
        .get("rows", {})
    )
    row_schemas = list(row_set_schema.get("properties", {}).values())
    row_schemas.extend(row_set_schema.get("patternProperties", {}).values())
    additional = row_set_schema.get("additionalProperties")
    if isinstance(additional, dict):
        row_schemas.append(additional)
    for row_schema in row_schemas:
        if not isinstance(row_schema, dict):
            continue
        if field_id in row_schema.get("properties", {}):
            return True
        if any(
            isinstance(pattern_schema, dict) and search(pattern, field_id)
            for pattern, pattern_schema in row_schema.get(
                "patternProperties", {}
            ).items()
        ):
            return True
        if isinstance(row_schema.get("additionalProperties"), dict):
            return True
    return False


def _row_cell_schemas(definition: dict, source: dict, field_id: str) -> list[dict]:
    schema_name = f"{source['origin']}_schema"
    row_set_schema = (
        definition.get(schema_name, {})
        .get("properties", {})
        .get(source["field_id"], {})
        .get("properties", {})
        .get("rows", {})
    )
    row_schemas = list(row_set_schema.get("properties", {}).values())
    row_schemas.extend(row_set_schema.get("patternProperties", {}).values())
    additional_row_schema = row_set_schema.get("additionalProperties")
    if isinstance(additional_row_schema, dict):
        row_schemas.append(additional_row_schema)
    cell_schemas = []
    for row_schema in row_schemas:
        if not isinstance(row_schema, dict):
            continue
        properties = row_schema.get("properties", {})
        if isinstance(properties.get(field_id), dict):
            cell_schemas.append(properties[field_id])
        cell_schemas.extend(
            schema
            for pattern, schema in row_schema.get("patternProperties", {}).items()
            if search(pattern, field_id) and isinstance(schema, dict)
        )
        additional = row_schema.get("additionalProperties")
        if isinstance(additional, dict):
            cell_schemas.append(additional)
    return cell_schemas


def _schema_json_types(schema: dict) -> set[str]:
    declared = schema.get("type")
    if isinstance(declared, str):
        types = {declared}
    elif isinstance(declared, list):
        types = set(declared)
    else:
        types = set()
    for keyword in ("anyOf", "oneOf", "allOf"):
        for variant in schema.get(keyword, ()):
            if isinstance(variant, dict):
                types.update(_schema_json_types(variant))
    return types


def _row_cell_schema_is_text(schema: dict) -> bool:
    value_schema = schema
    properties = schema.get("properties")
    if isinstance(properties, dict) and isinstance(properties.get("value"), dict):
        value_schema = properties["value"]
    types = _schema_json_types(value_schema)
    return "string" in types and types <= {"string", "null"}


def _row_cell_is_text(definition: dict, source: dict, field_id: str) -> bool:
    schemas = _row_cell_schemas(definition, source, field_id)
    return (
        _row_cell_is_declared(definition, source, field_id)
        and bool(schemas)
        and all(_row_cell_schema_is_text(schema) for schema in schemas)
    )


def fact_column_ids(table: dict) -> set[str]:
    if table["row_source"]["origin"] != "facts":
        return set()
    protected = set()
    for column in table["columns"]:
        bindings = [column.get("binding"), *column.get("row_bindings", {}).values()]
        has_fact_ref = any(
            isinstance(binding, dict)
            and binding.get("kind") == "field"
            and binding["ref"]["origin"] == "facts"
            for binding in bindings
        )
        if column["role"] == "fact" or has_fact_ref:
            protected.add(column["id"])
    return protected


def _observed_number(fact: dict) -> Decimal | None:
    if fact.get("status") != "available" or isinstance(fact.get("value"), bool):
        return None
    try:
        number = Decimal(str(fact.get("value")))
    except InvalidOperation, TypeError, ValueError:
        return None
    return number if number.is_finite() and number >= 0 else None


def numeric_block_foreground(profile: dict, block_id: str, facts: dict) -> str | None:
    """Select a declared default color from an immutable numeric fact."""
    rule = profile.get("block_value_colors", {}).get(block_id)
    if rule is None:
        return None
    fact = facts.get(rule["field_id"], {})
    if fact.get("status") != "available" or fact.get("value") is None:
        return rule["unavailable_color"]
    require(not isinstance(fact["value"], bool), "INVALID_CONTENT", 422)
    try:
        value = Decimal(str(fact["value"]))
    except InvalidOperation, TypeError, ValueError:
        require(False, "INVALID_CONTENT", 422)
    require(value.is_finite(), "INVALID_CONTENT", 422)
    for interval in rule["ranges"]:
        lower, upper = interval["min"], interval["max"]
        if (lower is None or value >= Decimal(str(lower))) and (
            upper is None or value < Decimal(str(upper))
        ):
            return interval["color"]
    require(
        False, "INVALID_CONTENT", 422, "숫자 색상 구간이 관측값을 포함하지 않습니다."
    )


def inactive_blocks(definition: dict, facts: dict) -> set[str]:
    """Apply declared visibility facts and observed-sample finding policies."""
    hidden = set()
    for condition in definition.get(FLOW_PRINT_LAYOUT, {}).get(
        "conditional_visibility", []
    ):
        decision = facts.get(condition["field_id"], {})
        require(
            decision.get("status") == "available"
            and isinstance(decision.get("value"), bool),
            "INVALID_CONTENT",
            422,
            "조건부 표시를 결정하는 읽기 전용 사실이 확인되지 않았습니다.",
        )
        if decision["value"] != condition["equals"]:
            hidden.update(condition["block_ids"])
    optional = definition.get(FLOW_PRINT_LAYOUT, {}).get("omit_unobserved", [])
    for block in definition.get("document_spec", {}).get("blocks", []):
        if (
            block["id"] in optional
            and facts.get(block["binding"]["field_id"], {}).get("status") != "available"
        ):
            hidden.add(block["id"])
    for condition in definition.get(FLOW_PRINT_LAYOUT, {}).get(
        "conditional_groups", []
    ):
        sample = facts.get(condition["sample_field"], {})
        matches = facts.get(condition["matches_field"], {})
        warnings = condition.get("unavailable_block_ids")
        if warnings is not None:
            sample_value = _observed_number(sample)
            matches_value = _observed_number(matches)
            if sample_value is None or sample_value == 0 or matches_value is None:
                hidden.update(condition["block_ids"])
            else:
                hidden.update(warnings)
                if matches_value == 0:
                    hidden.update(condition["block_ids"])
            continue
        if (
            sample.get("status") == matches.get("status") == "available"
            and sample.get("value", 0) > 0
            and matches.get("value") == 0
        ):
            hidden.update(condition["block_ids"])
    return hidden


def inactive_writing_fields(definition: dict, facts: dict) -> set[str]:
    hidden = inactive_blocks(definition, facts)
    if not hidden:
        return set()
    return {
        block["binding"]["field_id"]
        for block in definition["document_spec"]["blocks"]
        if block["id"] in hidden
        and block.get("binding", {}).get("origin") == "authored"
    }


def validate_profile(profile: dict, specification: dict) -> None:
    schema = deepcopy(SCHEMAS["PrintLayout"])
    color = deepcopy(SCHEMAS["Style"]["properties"]["foreground"])
    bound = {"type": ["number", "null"]}
    schema["properties"]["block_value_colors"] = {
        "type": "object",
        "additionalProperties": {
            "type": "object",
            "properties": {
                "field_id": {"type": "string", "minLength": 1},
                "unavailable_color": color,
                "ranges": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 32,
                    "items": {
                        "type": "object",
                        "properties": {"min": bound, "max": bound, "color": color},
                        "required": ["min", "max", "color"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["field_id", "ranges", "unavailable_color"],
            "additionalProperties": False,
        },
    }
    chart = schema["properties"]["charts"]["additionalProperties"]["properties"]
    reference = chart["y_reference_lines"]["items"]["properties"]
    chart["zero_reference_style"] = {
        "type": "object",
        "properties": {
            key: SCHEMAS["Style"]["properties"][key]
            for key in ("foreground", "border_width_pt", "border_style")
        },
        "additionalProperties": False,
    }
    chart["zero_reference_style"]["properties"]["border_style"] = {
        "type": "string",
        "enum": ["solid", "dashed", "dotted"],
    }
    chart["cell_height_pt"] = {
        "type": "number",
        "minimum": 1,
        "maximum": 600,
    }
    chart["y_reference_binding"] = {
        "type": "object",
        "properties": {
            "field_id": {"$ref": "#/components/schemas/Key"},
            "label": reference["label"],
            "style": reference["style"],
        },
        "required": ["field_id"],
        "additionalProperties": False,
    }
    key = {"$ref": "#/components/schemas/Key"}
    chart["zero_line_binding"] = key
    chart["value_sign_colors"] = {
        "type": "object",
        "properties": {
            name: chart["point_colors"]["additionalProperties"]
            for name in ("positive", "negative", "zero")
        },
        "required": ["positive", "negative"],
        "additionalProperties": False,
    }
    chart["selected_rows_binding"] = {
        "type": "object",
        "properties": {
            "field_id": key,
            "direction_field": key,
            "unmatched_policy": {"type": "string", "enum": ["error", "preserve"]},
            "colors": {
                "type": "object",
                "minProperties": 1,
                "additionalProperties": chart["point_colors"]["additionalProperties"],
            },
            "marker": {
                "type": "object",
                "properties": {
                    "series_index": {"type": "integer", "minimum": 0, "maximum": 7},
                    "radius_pt": {
                        "type": "number",
                        "exclusiveMinimum": 0,
                        "maximum": 8,
                    },
                    "legend_label": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 120,
                    },
                    "legend_radius_pt": {
                        "type": "number",
                        "exclusiveMinimum": 0,
                        "maximum": 8,
                    },
                },
                "required": ["series_index", "radius_pt"],
                "additionalProperties": False,
            },
        },
        "required": ["field_id", "direction_field", "colors"],
        "additionalProperties": False,
    }
    table_properties = schema["properties"]["tables"]["additionalProperties"][
        "properties"
    ]
    table_properties["max_rate_background"] = {
        "type": "object",
        "properties": {
            "numerator": key,
            "denominator": key,
            "color": table_properties["header_background"],
        },
        "required": ["numerator", "denominator", "color"],
        "additionalProperties": False,
    }
    table_properties["positive_count_background"] = {
        "type": "object",
        "properties": {"field_id": key, "color": table_properties["header_background"]},
        "required": ["field_id", "color"],
        "additionalProperties": False,
    }
    table_properties["status_background"] = {
        "type": "object",
        "properties": {
            "field_id": key,
            "equals": {"type": "string", "minLength": 1, "maxLength": 200},
            "color": table_properties["header_background"],
        },
        "required": ["field_id", "equals", "color"],
        "additionalProperties": False,
    }
    schema["properties"]["omit_unobserved"] = {
        "type": "array",
        "items": key,
        "uniqueItems": True,
    }
    schema["properties"]["conditional_visibility"] = {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "field_id": key,
                "equals": {"type": "boolean"},
                "block_ids": {
                    "type": "array",
                    "items": key,
                    "minItems": 1,
                    "uniqueItems": True,
                },
            },
            "required": ["field_id", "equals", "block_ids"],
            "additionalProperties": False,
        },
    }
    schema["properties"]["conditional_groups"] = {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "sample_field": key,
                "matches_field": key,
                "block_ids": {
                    "type": "array",
                    "items": key,
                    "minItems": 1,
                    "uniqueItems": True,
                },
                "unavailable_block_ids": {
                    "type": "array",
                    "items": key,
                    "minItems": 1,
                    "uniqueItems": True,
                },
            },
            "required": ["sample_field", "matches_field", "block_ids"],
            "additionalProperties": False,
        },
    }
    validate(schema, profile)
    blocks = {block["id"]: block for block in specification["blocks"]}
    for block_id, rule in profile.get("block_value_colors", {}).items():
        block = blocks.get(block_id, {})
        require(
            block.get("kind") == "field"
            and block.get("binding")
            == {"origin": "facts", "field_id": rule["field_id"]},
            "INVALID_CONTENT",
            422,
        )
        previous_upper = None
        for index, interval in enumerate(rule["ranges"]):
            lower = (
                Decimal(str(interval["min"])) if interval["min"] is not None else None
            )
            upper = (
                Decimal(str(interval["max"])) if interval["max"] is not None else None
            )
            require(
                (lower is None or lower.is_finite())
                and (upper is None or upper.is_finite())
                and (lower is None or upper is None or lower < upper)
                and (
                    not index
                    or previous_upper is not None
                    and lower is not None
                    and lower >= previous_upper
                ),
                "INVALID_CONTENT",
                422,
            )
            previous_upper = upper
    repeat_items = {
        item["id"]: item
        for block in specification["blocks"]
        if block["kind"] == "repeat"
        for item in block["item_blocks"]
    }
    chart_specs = {
        block["id"]: block for block in _chart_blocks(specification["blocks"])
    }
    visibility_targets = set()
    for condition in profile.get("conditional_visibility", []):
        targets = set(condition["block_ids"])
        require(
            targets <= blocks.keys() and targets.isdisjoint(visibility_targets),
            "INVALID_CONTENT",
            422,
        )
        visibility_targets.update(targets)
    for target in profile.get("omit_unobserved", []):
        block = blocks.get(target, {})
        require(
            block.get("kind") == "field"
            and not block["required_display"]
            and block["binding"]["origin"] == "facts",
            "INVALID_CONTENT",
            422,
        )
    for condition in profile.get("conditional_groups", []):
        require(set(condition["block_ids"]) <= blocks.keys(), "INVALID_CONTENT", 422)
        warnings = set(condition.get("unavailable_block_ids", []))
        require(
            warnings.isdisjoint(condition["block_ids"])
            and all(blocks.get(key, {}).get("kind") == "fixed" for key in warnings),
            "INVALID_CONTENT",
            422,
        )
    tables = {key: block for key, block in blocks.items() if block["kind"] == "table"}
    repeats = {key for key, block in blocks.items() if block["kind"] == "repeat"}
    table_order = {
        key: (index, -1)
        for index, block in enumerate(specification["blocks"])
        if block["kind"] == "table"
        for key in (block["id"],)
    }
    for block_index, block in enumerate(specification["blocks"]):
        if block["kind"] == "repeat":
            tables.update(
                {
                    item["id"]: item
                    for item in block["item_blocks"]
                    if item["kind"] == "child_table"
                }
            )
            table_order.update(
                {
                    item["id"]: (block_index, item_index)
                    for item_index, item in enumerate(block["item_blocks"])
                    if item["kind"] == "child_table"
                }
            )
    assigned = set()
    for row_index, row in enumerate(profile.get("rows", ())):
        require(
            sum(region["width_pct"] for region in row["regions"]) <= 100.001,
            "INVALID_CONTENT",
            422,
        )
        require(
            "header_left_text" not in row
            or row_index == 0
            or bool(row.get("page_break_before")),
            "INVALID_CONTENT",
            422,
        )
        if connector := row.get("connector"):
            if connector["direction"] == "horizontal":
                require(
                    len(row["regions"]) >= 2 and row.get("gap_pt", 0) > 0,
                    "INVALID_CONTENT",
                    422,
                )
            else:
                previous = profile["rows"][row_index - 1] if row_index else None
                require(
                    previous is not None
                    and len(previous["regions"]) % 2 == 1
                    and previous.get("connector", {}).get("direction") != "from_above"
                    and len(row["regions"]) == 1
                    and row.get("space_before_pt", 0) > 0
                    and not row.get("page_break_before")
                    and not row.get("rule_before")
                    and not row.get("header_right_text")
                    and "header_left_text" not in row,
                    "INVALID_CONTENT",
                    422,
                )
        for region in row["regions"]:
            ids = set(region["block_ids"])
            require(ids <= blocks.keys() and not ids & assigned, "INVALID_CONTENT", 422)
            children = region.get("stack_regions")
            require(
                "stack_gap_pt" not in region or children is not None,
                "INVALID_CONTENT",
                422,
            )
            if children is not None:
                flattened = [key for child in children for key in child["block_ids"]]
                require(
                    region.get("flow", "stack") == "stack"
                    and flattened == region["block_ids"],
                    "INVALID_CONTENT",
                    422,
                    "중첩 카드 순서는 부모에 선언한 의미 블록 순서와 같아야 합니다.",
                )
            if "inline_space_after_pt" in region:
                require(
                    region.get("flow", "stack") == "inline",
                    "INVALID_CONTENT",
                    422,
                )
            if region.get("flow", "stack") == "inline":
                require(
                    all(blocks[key]["kind"] in {"fixed", "field"} for key in ids),
                    "INVALID_CONTENT",
                    422,
                )
            assigned.update(ids)
    require(
        profile.get("block_styles", {}).keys() <= blocks.keys() | repeat_items.keys()
        and profile.get("label_styles", {}).keys()
        <= blocks.keys() | repeat_items.keys(),
        "INVALID_CONTENT",
        422,
    )
    require(
        all(
            block_id in blocks and blocks[block_id]["kind"] in {"field", "fixed"}
            for block_id in profile.get("block_layouts", {})
        ),
        "INVALID_CONTENT",
        422,
    )
    require(
        profile.get("repeat_styles", {}).keys() <= repeats,
        "INVALID_CONTENT",
        422,
    )
    for repeat_id, repeat_style in profile.get("repeat_styles", {}).items():
        repeat_items_by_id = {
            item["id"]: item for item in blocks[repeat_id]["item_blocks"]
        }
        used_items = set()
        for row in repeat_style.get("rows", ()):
            require(
                sum(region["width_pct"] for region in row["regions"]) <= 100.001,
                "INVALID_CONTENT",
                422,
            )
            for region in row["regions"]:
                ids = region["block_ids"]
                require(
                    set(ids) <= repeat_items_by_id.keys()
                    and not used_items.intersection(ids),
                    "INVALID_CONTENT",
                    422,
                )
                children = region.get("stack_regions")
                require(
                    "stack_gap_pt" not in region or children is not None,
                    "INVALID_CONTENT",
                    422,
                )
                if children is not None:
                    flattened = [
                        child_id
                        for child in children
                        for child_id in child["block_ids"]
                    ]
                    require(
                        region.get("flow", "stack") == "stack" and flattened == ids,
                        "INVALID_CONTENT",
                        422,
                    )
                if region.get("flow", "stack") == "inline":
                    require(
                        all(
                            repeat_items_by_id[item_id]["kind"] in {"field", "fixed"}
                            for item_id in ids
                        ),
                        "INVALID_CONTENT",
                        422,
                    )
                used_items.update(ids)
    title_block_id = profile.get("title_block_id")
    require(
        title_block_id is None
        or blocks.get(title_block_id, {}).get("kind") in {"field", "fixed"},
        "INVALID_CONTENT",
        422,
    )
    header_ids = profile.get("header_right_block_ids", ())
    require(
        all(
            key in blocks
            and (
                blocks[key]["kind"] == "fixed"
                or (
                    blocks[key]["kind"] == "field"
                    and blocks[key]["binding"]["origin"] == "facts"
                )
            )
            for key in header_ids
        ),
        "INVALID_CONTENT",
        422,
    )
    footer_block_ids = set(profile.get("footer_block_ids", ()))
    require(
        footer_block_ids <= blocks.keys()
        and all(blocks[key]["kind"] in {"fixed", "field"} for key in footer_block_ids)
        and title_block_id not in footer_block_ids
        and not footer_block_ids & assigned,
        "INVALID_CONTENT",
        422,
    )
    for key, policy in profile.get("charts", {}).items():
        chart = chart_specs.get(key, {})
        require(chart.get("kind") in {"chart", "child_chart"}, "INVALID_CONTENT", 422)
        if "quadrant_labels" in policy:
            require(
                chart["chart_kind"] == "bubble"
                and len(chart["y_fields"]) == 1
                and chart.get("series_field")
                and not {
                    "render_mode",
                    "y_scale",
                    "y_bands",
                    "y_reference_lines",
                }.intersection(policy),
                "INVALID_CONTENT",
                422,
            )
        render_mode = policy.get("render_mode", chart.get("chart_kind"))
        require(
            "value_thousands_separator" not in policy
            or render_mode in {"line", "waterfall", "inline_bars"},
            "INVALID_CONTENT",
            422,
        )
        require(
            "x_tick_stride" not in policy
            or (
                render_mode in {"line", "bar", "stacked_bar"}
                and type(policy["x_tick_stride"]) is int
                and 1 <= policy["x_tick_stride"] <= 500
                and "x_tick_calendar_days" not in policy
                and "x_tick_calendar_months" not in policy
            ),
            "INVALID_CONTENT",
            422,
        )
        require(
            "secondary_value_style" not in policy
            or (
                render_mode in {"horizontal_bar", "magnitude_track"}
                and isinstance(chart.get("secondary_point_label_field"), str)
            ),
            "INVALID_CONTENT",
            422,
        )
        if "missing_series_band" in policy:
            band = policy["missing_series_band"]
            y_fields = chart.get("y_fields", ())
            series_index = band.get("series_index") if isinstance(band, dict) else None
            require(
                render_mode == "line"
                and type(series_index) is int
                and 0 <= series_index < len(y_fields)
                and y_fields[series_index] == band.get("series_field"),
                "INVALID_CONTENT",
                422,
            )
        if scatter_lines := policy.get("scatter_lines"):
            require(
                render_mode == "bubble"
                and len(chart.get("y_fields", ())) == 1
                and "quadrant_labels" not in policy
                and len({line["kind"] for line in scatter_lines}) == len(scatter_lines),
                "INVALID_CONTENT",
                422,
            )
        require(
            not any(
                key in policy
                for key in (
                    "zero_line",
                    "zero_line_binding",
                    "value_show_positive_sign",
                )
            )
            or (
                render_mode in {"horizontal_bar", "magnitude_track"}
                and len(chart.get("y_fields", [])) == 1
            ),
            "INVALID_CONTENT",
            422,
        )
        selection = policy.get("selected_rows_binding", {})
        marker = selection.get("marker")
        require(
            not policy.get("value_sign_colors")
            or (
                render_mode in {"bar", "horizontal_bar", "magnitude_track"}
                and len(chart.get("y_fields", ())) == 1
            ),
            "INVALID_CONTENT",
            422,
        )
        require(
            not selection
            or marker
            or (
                (
                    chart.get("chart_kind") == "bubble"
                    or render_mode in {"bar", "horizontal_bar", "magnitude_track"}
                )
                and len(chart.get("y_fields", ())) == 1
            ),
            "INVALID_CONTENT",
            422,
        )
        if marker:
            require(
                render_mode == "line"
                and marker["series_index"] < len(chart.get("y_fields", ()))
                and ("legend_label" not in marker or len(selection["colors"]) == 1),
                "INVALID_CONTENT",
                422,
            )
        for point_marker in policy.get("point_markers", {}).values():
            require(
                render_mode == "line"
                and point_marker["series_index"] < len(chart.get("y_fields", ())),
                "INVALID_CONTENT",
                422,
            )
        require(
            "point_marker_legend" not in policy or render_mode == "line",
            "INVALID_CONTENT",
            422,
        )
        cell_height = policy.get("cell_height_pt")
        require(
            cell_height is None
            or (
                chart.get("chart_kind") == "heatmap"
                and render_mode == "heatmap"
                and type(cell_height) in (int, float)
                and isfinite(cell_height)
                and 1 <= cell_height <= 600
            ),
            "INVALID_CONTENT",
            422,
        )
        if scale := policy.get("heatmap_scale"):
            require(
                chart.get("chart_kind") == "heatmap" and render_mode == "heatmap",
                "INVALID_CONTENT",
                422,
            )
            minimum, maximum = scale["min"], scale["max"]
            require(
                type(minimum) in (int, float)
                and type(maximum) in (int, float)
                and isfinite(minimum)
                and isfinite(maximum)
                and minimum < maximum,
                "INVALID_CONTENT",
                422,
            )
            rgb_palette = scale.get("rgb_palette")
            if rgb_palette is not None:
                require(
                    len(rgb_palette) in {2, 3}
                    and all(
                        len(stop) == 3
                        and all(
                            type(channel) in (int, float)
                            and isfinite(channel)
                            and 0 <= channel <= 1
                            for channel in stop
                        )
                        for stop in rgb_palette
                    ),
                    "INVALID_CONTENT",
                    422,
                )
            if "ink_threshold" in scale:
                require(
                    type(scale["ink_threshold"]) in (int, float)
                    and isfinite(scale["ink_threshold"]),
                    "INVALID_CONTENT",
                    422,
                )
            require(
                "ink_absolute" not in scale or type(scale["ink_absolute"]) is bool,
                "INVALID_CONTENT",
                422,
            )
        if "count_fixed_decimals" in policy:
            require(render_mode == "composition_bar", "INVALID_CONTENT", 422)
        segment_label_mode = policy.get("segment_label_mode")
        require(
            segment_label_mode is None
            or (
                render_mode == "composition_bar"
                and segment_label_mode in {"count", "category_count_share"}
            ),
            "INVALID_CONTENT",
            422,
        )
        require(
            segment_label_mode != "category_count_share"
            or policy.get("show_value_labels") is True,
            "INVALID_CONTENT",
            422,
        )
        for option in (
            "caption_inset_pt",
            "caption_top_pt",
            "caption_bottom_pt",
        ):
            if option in policy:
                value = policy[option]
                require(
                    type(value) in (int, float)
                    and isfinite(value)
                    and 0 <= value <= 48,
                    "INVALID_CONTENT",
                    422,
                )
        require(
            "show_x_label" not in policy
            or (
                render_mode
                in {
                    "line",
                    "bar",
                    "interval",
                    "stacked_bar",
                    "waterfall",
                    "horizontal_bar",
                    "magnitude_track",
                }
                and type(policy["show_x_label"]) is bool
            ),
            "INVALID_CONTENT",
            422,
        )
        legend_detail = policy.get("legend_detail")
        require(
            legend_detail is None
            or (
                render_mode == "composition_bar"
                and legend_detail
                in {"two_line", "overflow", "category_only", "aligned_columns"}
            ),
            "INVALID_CONTENT",
            422,
        )
        require(
            "show_x_tick_labels" not in policy
            or render_mode in {"line", "bar", "stacked_bar"},
            "INVALID_CONTENT",
            422,
        )
        require(
            not {"legend_style", "legend_swatch"}.intersection(policy)
            or render_mode in {"bar", "stacked_bar"},
            "INVALID_CONTENT",
            422,
        )
        require(
            "peak_marker" not in policy or render_mode == "line",
            "INVALID_CONTENT",
            422,
        )
        require(
            "x_tick_priority_rule_style" not in policy
            or (
                render_mode in {"line", "bar", "stacked_bar"}
                and isinstance(chart.get("x_tick_priority_field"), str)
            ),
            "INVALID_CONTENT",
            422,
        )
        legend_position = policy.get("legend_position")
        require(
            legend_position is None
            or (
                render_mode == "line"
                and chart.get("chart_kind") == "line"
                and legend_position in {"bottom", "top_right"}
            )
            or (
                render_mode in {"bar", "stacked_bar"}
                and chart.get("chart_kind") == render_mode
                and legend_position == "top_right"
            )
            or (
                render_mode == "bubble"
                and bool(policy.get("scatter_lines"))
                and len(chart.get("y_fields", ())) == 1
                and legend_position == "bottom"
            ),
            "INVALID_CONTENT",
            422,
        )
        require(
            "partial_value_opacity" not in policy
            or (
                render_mode in {"line", "bar", "stacked_bar"}
                and isinstance(chart.get("observation_state_field"), str)
            ),
            "INVALID_CONTENT",
            422,
        )
        if "partial_observation_style" in policy:
            partial_style = policy["partial_observation_style"]
            require(
                chart.get("chart_kind") in {"line", "bar", "stacked_bar"}
                and render_mode in {"line", "bar", "stacked_bar"}
                and isinstance(chart.get("observation_state_field"), str)
                and bool(partial_style.get("background"))
                and partial_style.get("border_style") in {"solid", "dashed", "dotted"},
                "INVALID_CONTENT",
                422,
            )
        numeric_x_modes = {"bubble", "horizontal_interval"}
        horizontal_bar_modes = {"horizontal_bar", "magnitude_track"}
        axis_title_modes = numeric_x_modes | {"line", "bar", "interval"}
        vertical_y_label_modes = {"bubble", "line", "bar", "interval"}
        plot_margin_modes = (
            numeric_x_modes
            | horizontal_bar_modes
            | {
                "line",
                "bar",
                "stacked_bar",
                "interval",
            }
        )
        require(
            "axis_title_style" not in policy or render_mode in axis_title_modes,
            "INVALID_CONTENT",
            422,
        )
        require(
            "plot_margins_pt" not in policy
            or render_mode in plot_margin_modes
            or (chart.get("chart_kind") == "heatmap" and render_mode == "heatmap"),
            "INVALID_CONTENT",
            422,
        )
        require(
            "bar_width_ratio" not in policy or render_mode == "bar",
            "INVALID_CONTENT",
            422,
        )
        require(
            "bar_height_pt" not in policy or render_mode in horizontal_bar_modes,
            "INVALID_CONTENT",
            422,
        )
        require(
            "row_min_height_pt" not in policy or render_mode in horizontal_bar_modes,
            "INVALID_CONTENT",
            422,
        )
        line_point_inset = policy.get("line_point_inset_pt")
        require(
            "line_point_inset_pt" not in policy
            or (
                render_mode == "line"
                and type(line_point_inset) in (int, float)
                and isfinite(line_point_inset)
                and 0 <= line_point_inset <= 100
            ),
            "INVALID_CONTENT",
            422,
        )
        require(
            "x_tick_style" not in policy
            or render_mode
            in numeric_x_modes | {"line", "interval", "bar", "stacked_bar"},
            "INVALID_CONTENT",
            422,
        )
        require(
            "x_date_presentation" not in policy
            or (
                render_mode in {"line", "bar"}
                and policy["x_date_presentation"]
                in {
                    "month_day_slash",
                    "year_month_short",
                    "day_of_month",
                    "day_of_month_padded",
                }
            ),
            "INVALID_CONTENT",
            422,
        )
        require(
            "x_tick_calendar_days" not in policy
            or (
                render_mode == "line"
                and policy.get("x_date_presentation")
                in {"month_day_slash", "day_of_month", "day_of_month_padded"}
            ),
            "INVALID_CONTENT",
            422,
        )
        require(
            "x_tick_calendar_months" not in policy
            or (
                render_mode == "line"
                and policy.get("x_date_presentation") == "year_month_short"
                and type(policy["x_tick_calendar_months"]) is int
                and 1 <= policy["x_tick_calendar_months"] <= 12
            ),
            "INVALID_CONTENT",
            422,
        )
        require(
            policy.get("y_label_position") != "left-vertical"
            or render_mode in vertical_y_label_modes,
            "INVALID_CONTENT",
            422,
        )
        require(
            "y_label_offset_pt" not in policy
            or (
                render_mode in vertical_y_label_modes
                and policy.get("y_label_position") == "left-vertical"
            ),
            "INVALID_CONTENT",
            422,
        )
        require(
            "show_size_note" not in policy
            or (render_mode == "bubble" and bool(policy.get("size_label"))),
            "INVALID_CONTENT",
            422,
        )
        require(
            "x_value_suffix" not in policy
            or render_mode == "bar"
            or (render_mode == "bubble" and bool(policy.get("size_label"))),
            "INVALID_CONTENT",
            422,
        )
        interval_style_keys = {
            "interval_line_width_pt",
            "interval_cap_width_pt",
            "interval_cap_half_height_pt",
            "zero_reference_style",
        }
        require(
            not (interval_style_keys & policy.keys())
            or render_mode == "horizontal_interval",
            "INVALID_CONTENT",
            422,
        )
        for key, minimum, maximum in (
            ("interval_line_width_pt", 0, 8),
            ("interval_cap_width_pt", 0, 8),
            ("interval_cap_half_height_pt", 0, 12),
        ):
            if key in policy:
                value = policy[key]
                require(
                    type(value) in (int, float)
                    and isfinite(value)
                    and minimum <= value <= maximum
                    and (key == "interval_cap_half_height_pt" or value > 0),
                    "INVALID_CONTENT",
                    422,
                )
        require(
            "x_reference_lines" not in policy or render_mode == "horizontal_interval",
            "INVALID_CONTENT",
            422,
        )
        references = policy.get("x_reference_lines", ())
        require(len(references) <= 16, "INVALID_CONTENT", 422)
        for reference in references:
            style = reference.get("style", {})
            border_style = style.get("border_style", "dashed")
            border_width = style.get("border_width_pt", 1.2)
            require(
                "value" in reference
                and type(reference["value"]) in (int, float)
                and isfinite(reference["value"])
                and border_style in {"solid", "dashed", "dotted"}
                and type(border_width) in (int, float)
                and isfinite(border_width)
                and 0 < border_width <= 4,
                "INVALID_CONTENT",
                422,
            )
        require(
            "x_tick_position" not in policy
            or (
                render_mode == "horizontal_interval"
                and policy["x_tick_position"] in {"top", "bottom"}
            ),
            "INVALID_CONTENT",
            422,
        )
        if "point_label_heading" in policy:
            heading = policy["point_label_heading"]
            require(
                render_mode == "horizontal_interval"
                and isinstance(heading, str)
                and bool(heading.strip())
                and len(heading) <= 120,
                "INVALID_CONTENT",
                422,
            )
        if "y_tick_style" in policy:
            require(
                render_mode
                in {"line", "bar", "stacked_bar", "bubble", "interval", "waterfall"}
                and "quadrant_labels" not in policy,
                "INVALID_CONTENT",
                422,
                "이 그래프 유형은 숫자 Y축 눈금 서식을 지원하지 않습니다.",
            )
        for axis_name, options in policy.get("axis_contract", {}).items():
            supported = (
                axis_name == "x"
                and (
                    render_mode
                    in {
                        "bubble",
                        "horizontal_interval",
                        "horizontal_bar",
                        "magnitude_track",
                    }
                    or (
                        chart.get("chart_kind") == "inline_bars"
                        and render_mode == "inline_bars"
                    )
                )
            ) or (
                axis_name == "y"
                and render_mode
                in {"line", "bar", "stacked_bar", "bubble", "interval", "waterfall"}
            )
            bounds = options.get("bounds")
            require(
                supported
                and (
                    bounds is None
                    or all(value is None or isfinite(value) for value in bounds)
                )
                and (bounds is None or None in bounds or bounds[0] < bounds[1])
                and (
                    "flat_step" not in options
                    or isfinite(options["flat_step"])
                    and options["flat_step"] > 0
                )
                and (
                    "padding_ratio" not in options
                    or type(options["padding_ratio"]) in (int, float)
                    and isfinite(options["padding_ratio"])
                    and 0 <= options["padding_ratio"] <= 1
                )
                and (
                    "target_intervals" not in options
                    or type(options["target_intervals"]) is int
                    and 2 <= options["target_intervals"] <= 12
                ),
                "INVALID_CONTENT",
                422,
            )
        require(
            not policy.get("bubble_radius_policy")
            or (render_mode == "bubble" and chart.get("size_field")),
            "INVALID_CONTENT",
            422,
        )
        require(
            not policy.get("legend_value_order") or render_mode == "composition_bar",
            "INVALID_CONTENT",
            422,
        )
        require(
            "legend_inset_pt" not in policy or render_mode == "composition_bar",
            "INVALID_CONTENT",
            422,
        )
        selected_labels = policy.get("value_label_series")
        require(
            selected_labels is None
            or (
                render_mode == "line"
                and all(
                    0 <= index < len(chart.get("y_fields", ()))
                    for index in selected_labels
                )
            ),
            "INVALID_CONTENT",
            422,
        )
        require(
            not policy.get("missing_value_marker") or render_mode == "line",
            "INVALID_CONTENT",
            422,
        )
        require(
            not policy.get("highlight_max_color") or render_mode == "bar",
            "INVALID_CONTENT",
            422,
        )
        require(
            not (
                policy.get("interval_positive_color")
                or policy.get("interval_negative_color")
            )
            or render_mode == "horizontal_interval",
            "INVALID_CONTENT",
            422,
        )
        require(
            not (
                policy.get("y_reference_binding") or policy.get("reference_above_color")
            )
            or (
                chart.get("chart_kind") == "bubble"
                and len(chart.get("y_fields", ())) == 1
            ),
            "INVALID_CONTENT",
            422,
        )
        require(
            not policy.get("y_reference_binding")
            or not policy.get("y_reference_lines"),
            "INVALID_CONTENT",
            422,
        )
        bands = policy.get("point_bands", ())
        if bands:
            require(
                render_mode == "line" and policy.get("y_scale") is not None,
                "INVALID_CONTENT",
                422,
            )
            expected = policy["y_scale"]["min"]
            for band in bands:
                require(
                    isfinite(band["min"])
                    and isfinite(band["max"])
                    and band["min"] == expected
                    and band["min"] < band["max"],
                    "INVALID_CONTENT",
                    422,
                )
                expected = band["max"]
            require(expected == policy["y_scale"]["max"], "INVALID_CONTENT", 422)
        palette = policy.get("palette")
        is_heatmap_scale_palette = (
            chart.get("chart_kind") == "heatmap"
            and "heatmap_scale" in policy
            and palette is not None
            and len(palette) in {2, 3}
        )
        is_composition_bar_palette = (
            render_mode == "composition_bar"
            and chart.get("chart_kind") == "composition"
            and len(chart.get("y_fields", ())) == 1
            and palette is not None
        )
        is_horizontal_interval_palette = (
            render_mode == "horizontal_interval"
            and chart.get("chart_kind") == "interval"
            and len(chart.get("y_fields", ())) == 3
            and palette is not None
            and len(palette) == 2
        )
        is_quadrant_palette = (
            "quadrant_labels" in policy and palette is not None and len(palette) == 4
        )
        require(
            palette is None
            or len(palette) == len(chart.get("y_fields", ()))
            or is_heatmap_scale_palette
            or is_composition_bar_palette
            or is_horizontal_interval_palette
            or is_quadrant_palette,
            "INVALID_CONTENT",
            422,
        )
        y_scale = policy.get("y_scale")
        require(
            y_scale is None or y_scale["min"] < y_scale["max"],
            "INVALID_CONTENT",
            422,
        )
        if y_scale is not None:
            require(
                isfinite(y_scale["min"]) and isfinite(y_scale["max"]),
                "INVALID_CONTENT",
                422,
            )
        line_styles = policy.get("line_styles")
        if line_styles is not None:
            require(
                len(line_styles) == len(chart.get("y_fields", ()))
                and (policy.get("render_mode", chart["chart_kind"]) == "line"),
                "INVALID_CONTENT",
                422,
            )
        y_bands = policy.get("y_bands", ())
        references = policy.get("y_reference_lines", ())
        if references:
            require(
                policy.get("render_mode", chart["chart_kind"])
                in {"line", "bar", "stacked_bar", "interval", "waterfall", "bubble"},
                "INVALID_CONTENT",
                422,
            )
            for reference in references:
                require(
                    isfinite(reference["value"])
                    and reference.get("style", {}).get("border_style", "dashed")
                    != "none"
                    and (
                        y_scale is None
                        or y_scale["min"] <= reference["value"] <= y_scale["max"]
                    ),
                    "INVALID_CONTENT",
                    422,
                )
        if y_bands:
            require(y_scale is not None, "INVALID_CONTENT", 422)
            previous_max = y_scale["min"]
            for band in y_bands:
                require(
                    isfinite(band["min"])
                    and isfinite(band["max"])
                    and y_scale["min"] <= band["min"] < band["max"]
                    and band["max"] <= y_scale["max"]
                    and band["min"] >= previous_max,
                    "INVALID_CONTENT",
                    422,
                )
                previous_max = band["max"]
        for text_key, style_key in (
            ("inner_title", "inner_title_style"),
            ("subtitle", "subtitle_style"),
        ):
            if text_key not in policy:
                continue
            require(
                isinstance(policy[text_key], str)
                and bool(policy[text_key].strip())
                and (
                    chart.get("chart_kind") != "inline_bars"
                    or policy.get("render_mode")
                    in {"horizontal_bar", "magnitude_track"}
                )
                and policy.get(style_key, {}).get("text_align", "left")
                in {"left", "center", "right"},
                "INVALID_CONTENT",
                422,
            )
        require(
            policy.get("render_mode") != "horizontal_interval"
            or (
                chart.get("chart_kind") == "interval"
                and len(chart.get("y_fields", ())) == 3
            ),
            "INVALID_CONTENT",
            422,
        )
        require(
            policy.get("render_mode") != "composition_bar"
            or (
                chart.get("chart_kind") == "composition"
                and len(chart.get("y_fields", ())) == 1
            ),
            "INVALID_CONTENT",
            422,
        )
        require(
            policy.get("render_mode") not in {"horizontal_bar", "magnitude_track"}
            or (
                chart.get("chart_kind") in {"bar", "inline_bars"}
                and len(chart.get("y_fields", ())) == 1
            ),
            "INVALID_CONTENT",
            422,
        )
    for key, policy in profile.get("tables", {}).items():
        table = tables.get(key, {})
        require(table.get("kind") in {"table", "child_table"}, "INVALID_CONTENT", 422)
        original = {column["id"] for column in table["columns"]}
        if rule := policy.get("level_backgrounds"):
            require(rule["column_id"] in fact_column_ids(table), "INVALID_CONTENT", 422)
        hidden = set(policy.get("hidden_column_ids", ()))
        require(hidden <= original, "INVALID_CONTENT", 422)
        require(
            not policy.get("row_group_rule")
            or not policy.get("transpose_header_column"),
            "INVALID_CONTENT",
            422,
        )
        if header_column := policy.get("transpose_header_column"):
            require(
                header_column in original
                and not hidden
                and not policy.get("column_groups")
                and not policy.get("suppress_header")
                and not policy.get("continuation_of"),
                "INVALID_CONTENT",
                422,
            )
        require(
            all(set(row) <= original for row in policy.get("cell_styles", {}).values()),
            "INVALID_CONTENT",
            422,
        )
        used, groups = set(), set()
        for group in policy.get("column_groups", ()):
            ids = set(group["column_ids"])
            require(
                ids <= original
                and not ids & used
                and group["id"] not in groups
                and (group["id"] not in original or ids == {group["id"]}),
                "INVALID_CONTENT",
                422,
            )
            used.update(ids)
            groups.add(group["id"])
        for column_policy in ("column_widths_pct", "header_alignments"):
            require(
                policy.get(column_policy, {}).keys() <= original | groups,
                "INVALID_CONTENT",
                422,
            )
    for key, policy in profile.get("tables", {}).items():
        continuation_of = policy.get("continuation_of")
        if continuation_of is None:
            continue
        host = tables.get(continuation_of)
        child = tables.get(key)
        require(
            host is not None
            and child is not None
            and table_order[continuation_of] < table_order[key]
            and not profile.get("tables", {})
            .get(continuation_of, {})
            .get("continuation_of")
            and [column["id"] for column in host["columns"]]
            == [column["id"] for column in child["columns"]],
            "INVALID_CONTENT",
            422,
        )


def _project_table(policy: dict, columns: set[str]) -> dict:
    projected = {**policy}
    projected.pop("level_backgrounds", None)
    projected.pop("max_rate_background", None)
    projected.pop("status_background", None)
    projected.pop("positive_count_background", None)
    if projected.get("transpose_header_column") not in columns:
        projected.pop("transpose_header_column", None)
    if "cell_styles" in policy:
        projected["cell_styles"] = {
            row_id: {key: style for key, style in row.items() if key in columns}
            for row_id, row in policy["cell_styles"].items()
            if any(key in columns for key in row)
        }
    if "hidden_column_ids" in policy:
        projected["hidden_column_ids"] = [
            key for key in policy["hidden_column_ids"] if key in columns
        ]
    if "column_groups" in policy:
        groups = []
        for group in policy["column_groups"]:
            ids = [key for key in group["column_ids"] if key in columns]
            if ids:
                groups.append({**group, "column_ids": ids})
        projected["column_groups"] = groups
        columns = columns | {group["id"] for group in groups}
    for column_policy in ("column_widths_pct", "header_alignments"):
        if column_policy in policy:
            projected[column_policy] = {
                key: value
                for key, value in policy[column_policy].items()
                if key in columns
            }
    return projected


def project_profile(
    profile: dict,
    blocks: list[dict],
    *,
    ordered: bool,
    repeat_table_aliases: dict[str, str] | None = None,
    repeat_item_aliases: dict[str, str] | None = None,
) -> dict:
    visible = {block["id"]: block for block in blocks}
    nested_visible = {
        child["id"]: child
        for block in blocks
        for item in block.get("repeat_items", ())
        for child in item["blocks"]
    }
    all_visible = {**visible, **nested_visible}
    item_aliases = repeat_item_aliases or {}
    visible_by_item = {}
    for rendered_id, item_id in item_aliases.items():
        if rendered_id in nested_visible:
            visible_by_item.setdefault(item_id, []).append(rendered_id)
    result = {
        key: profile[key]
        for key in (
            "version",
            "page",
            "theme",
            "header_text",
            "header_style",
            "header_brand_style",
            "header_right_text",
            "header_right_style",
            "kicker",
            "footer_text",
            "footer_style",
            "page_number_style",
            "page_number_format",
        )
        if key in profile
    }
    result.update(
        header_align=profile.get("header_align", "left"),
        footer_align=profile.get("footer_align", "left"),
        show_section_rule=profile.get("show_section_rule", True),
        page_number_format=profile.get("page_number_format", "page"),
    )
    rows = []
    previous_intact = False
    for row in profile.get("rows", ()) if not ordered else ():
        regions = []
        for region in row["regions"]:
            ids = [key for key in region["block_ids"] if key in visible]
            if ids:
                projected_region = {**region, "block_ids": ids}
                if "stack_regions" in region:
                    projected_region["stack_regions"] = [
                        {**child, "block_ids": child_ids}
                        for child in region["stack_regions"]
                        if (
                            child_ids := [
                                key for key in child["block_ids"] if key in visible
                            ]
                        )
                    ]
                regions.append(projected_region)
        intact = len(regions) == len(row["regions"])
        if regions:
            projected_row = {**row, "regions": regions}
            connector = row.get("connector", {})
            if not intact or (
                connector.get("direction") == "from_above" and not previous_intact
            ):
                projected_row.pop("connector", None)
            rows.append(projected_row)
        previous_intact = intact and bool(regions)
    if rows:
        result["rows"] = rows
    for key in ("block_styles", "label_styles", "charts"):
        if key in profile:
            projected = {}
            for block_id, value in profile[key].items():
                if block_id in all_visible:
                    projected[block_id] = value
                for rendered_id in visible_by_item.get(block_id, ()):
                    projected[rendered_id] = value
            result[key] = projected
    if "block_layouts" in profile:
        block_layouts = {
            block_id: value
            for block_id, value in profile["block_layouts"].items()
            if block_id in visible
        }
        if block_layouts:
            result["block_layouts"] = block_layouts
    if "repeat_styles" in profile:
        repeat_styles = {
            block_id: value
            for block_id, value in profile["repeat_styles"].items()
            if block_id in visible
        }
        if repeat_styles:
            result["repeat_styles"] = repeat_styles
    if "tables" in profile:
        result["tables"] = {
            block_id: _project_table(
                policy, {column["id"] for column in visible[block_id]["columns"]}
            )
            for block_id, policy in profile["tables"].items()
            if block_id in visible
        }
        aliases = repeat_table_aliases or {}
        for block in blocks:
            for item in block.get("repeat_items", ()):
                for child in item["blocks"]:
                    source_id = aliases.get(child["id"])
                    if child["kind"] == "table" and source_id in profile["tables"]:
                        result["tables"][child["id"]] = _project_table(
                            profile["tables"][source_id],
                            {column["id"] for column in child["columns"]},
                        )
    if profile.get("title_block_id") in visible:
        result["title_block_id"] = profile["title_block_id"]
    if "footer_block_ids" in profile:
        footer_block_ids = [
            block_id for block_id in profile["footer_block_ids"] if block_id in visible
        ]
        if footer_block_ids:
            result["footer_block_ids"] = footer_block_ids
    if "header_right_block_ids" in profile:
        result["header_right_block_ids"] = [
            key for key in profile["header_right_block_ids"] if key in visible
        ]
        header_values = [
            visible[key].get("text", "").strip()
            for key in profile["header_right_block_ids"]
            if key in visible
        ]
        result["header_right_text"] = " | ".join(
            value for value in header_values if value
        )
    return result
