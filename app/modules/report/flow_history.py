"""Compare flow revisions by persisted field, row and layout identities."""

import json

MISSING = object()


def _entry(label: str, value: object, values: dict, positions: dict) -> None:
    if not isinstance(value, dict) or set(value) != {"order", "rows"}:
        values[label] = value
        return
    for index, row_id in enumerate(value["order"]):
        row_key = f"{label}:row:{row_id}"
        positions[row_key] = index
        for cell_id, cell in value["rows"][row_id].items():
            values[f"{row_key}:cell:{cell_id}"] = cell


def _projection(revision: dict, definition: dict) -> tuple[dict, dict]:
    body = revision["body"]
    data = body["data"]
    layout = body["layout_patch"]
    values = {
        "report:title": revision["title"],
        "report:delivery": revision["delivery_config"],
    }
    positions = {}
    for name in ("authored", "facts", "authored_evidence"):
        for field_id, value in data[name].items():
            _entry(f"{name}:{field_id}", value, values, positions)
    for item in body["followups"]:
        values[f"followup:{item['action_key']}"] = item
    for index, identity in enumerate(
        layout["block_order"]
        or [item["id"] for item in definition["document_spec"]["blocks"]]
    ):
        positions[f"layout:block:{identity}"] = index
    for block_id in layout["hidden_block_ids"]:
        values[f"layout:block:{block_id}:hidden"] = True
    for table in layout["tables"]:
        key = f"layout:table:{table['table_id']}"
        for name, value in table.items():
            if name != "table_id":
                values[f"{key}:{name}"] = value
    for style in layout["styles"]:
        key = json.dumps(style["target"], ensure_ascii=False, sort_keys=True)
        values[f"layout:style:{key}"] = style
    return values, positions


def _text(value: object) -> str:
    return (
        value
        if isinstance(value, str)
        else json.dumps(value, ensure_ascii=False, sort_keys=True)
    )


def _changes(before: dict, after: dict, *, changed_kind: str) -> list[dict]:
    result = []
    for key in sorted(before.keys() | after.keys()):
        old, new = before.get(key, MISSING), after.get(key, MISSING)
        if old == new:
            continue
        change = {
            "kind": "added"
            if old is MISSING
            else "removed"
            if new is MISSING
            else changed_kind,
            "item_id": key,
        }
        if old is not MISSING:
            change["before"] = _text(old)
        if new is not MISSING:
            change["after"] = _text(new)
        result.append(change)
    return result


def diff(
    left: dict, right: dict, left_definition: dict, right_definition: dict
) -> dict:
    old_values, old_positions = _projection(left, left_definition)
    new_values, new_positions = _projection(right, right_definition)
    return {
        "left_id": left["id"],
        "right_id": right["id"],
        "mode": "section",
        "changes": (
            _changes(old_values, new_values, changed_kind="modified")
            + _changes(old_positions, new_positions, changed_kind="moved")
        ),
    }
