"""Resolve reviewed public form mappings using values from a single calculation run."""

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from app.core.contracts import SCHEMAS, digest, validate
from app.core.exceptions import require
from app.modules.report.numeric_display import format_numeric_value


def _display_source(
    binding: Any, values: "ReportValues", row: dict | None
) -> str | None:
    """Format a reviewed original form expression without changing its values."""
    if binding is None:
        return None
    if not isinstance(binding, dict):
        return str(binding)
    if binding["kind"] == "compound":
        parts = [_display_source(part, values, row) for part in binding["parts"]]
        return None if None in parts else "".join(parts)
    value = values.read(binding, row)
    if value is None:
        return None
    formatting = binding.get("format")
    if formatting is None:
        if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
            return format_numeric_value(value)
        return str(value)
    require(
        formatting in {"two", "one", "pct_two", "pct_one", "int", "integer"},
        "INVALID_CONTENT",
        422,
    )
    places = {"int": 0, "integer": 0, "one": 1, "pct_one": 1, "two": 2, "pct_two": 2}[
        formatting
    ]
    text = format_numeric_value(
        value,
        fixed_decimals=places,
        thousands_separator=formatting in {"int", "integer"},
    )
    return text + ("%" if formatting.startswith("pct_") else "")


def _scalar(value: Any, value_type: str, unit: str, evidence_id: str) -> dict:
    if value is not None:
        if value_type == "decimal":
            value = format(Decimal(str(value)).normalize(), "f")
        elif value_type == "integer":
            require(type(value) is int, "INVALID_CONTENT", 422)
        elif value_type in {"text", "date", "datetime"}:
            value = str(value)
    return {
        "value": value,
        "unit": unit,
        "status": "not_observed" if value is None else "available",
        "verification": "raw_computed",
        "evidence_ids": [evidence_id],
    }


@dataclass
class ReportValues:
    result: dict
    metrics: dict
    tables: dict

    def read(self, binding, row=None):
        if not isinstance(binding, dict):
            return binding
        kind = binding["kind"]
        if kind == "display":
            source = binding["source"]
            text = _display_source(source, self, row)
            if (
                text is None
                or source["kind"] == "compound"
                or "template" not in binding
            ):
                return text
            raw = self.read(source, row)
            if not isinstance(raw, (int, float, Decimal)) or isinstance(raw, bool):
                return text
            template = re.fullmatch(
                r"([^\[\]]*)\[[^\[\]]+\]([^\[\]]*)", binding["template"]
            )
            if template:
                prefix, suffix = template.groups()
                if suffix.strip() and text.endswith(suffix.strip()):
                    suffix = ""
                return prefix + text + suffix
            return text
        if kind == "path":
            value = self.result
            for key in binding["keys"]:
                value = value[key]
            return value
        if kind == "root":
            return self.result[binding["key"]]
        if kind == "metric":
            return self.metrics[binding["section"], binding["metric"]]
        if kind == "literal":
            return binding["value"]
        if kind == "system":
            return self.result[binding["field"]]
        if kind == "source_names":
            return self.result["source_names"]
        if kind == "row":
            return row[binding["key"]]
        if kind == "compound":
            parts = [self.read(part, row) for part in binding["parts"]]
            return None if None in parts else "".join(str(part) for part in parts)
        if kind == "cell":
            records = self.tables[binding["table"]]
            if "match" in binding:
                records = [
                    r
                    for r in records
                    if all(r[k] == v for k, v in binding["match"].items())
                ]
                require(len(records) <= 1, "INVALID_CONTENT", 422)
                return records[0][binding["key"]] if records else None
            index = binding["row"]
            return records[index][binding["key"]] if len(records) > index else None
        if kind == "calculation":
            left, right = (self.read(arg, row) for arg in binding["args"])
            if left is None or right is None:
                return None
            left, right = Decimal(str(left)), Decimal(str(right))
            if binding["op"] == "subtract":
                return left - right
            require(binding["op"] in {"divide", "percent"}, "INVALID_CONTENT", 422)
            return (
                left * (100 if binding["op"] == "percent" else 1) / right
                if right
                else None
            )
        if kind == "aggregate":
            values = [
                r[binding["key"]]
                for r in self.tables[binding["table"]]
                if r[binding["key"]] is not None
            ]
            if binding["op"] == "count":
                return len(values)
            return (
                {"sum": sum, "min": min, "max": max}[binding["op"]](values)
                if values
                else None
            )
        if kind == "max_row":
            observed = [
                r for r in self.tables[binding["table"]] if r[binding["by"]] is not None
            ]
            return (
                max(observed, key=lambda r: r[binding["by"]])[binding["key"]]
                if observed
                else None
            )
        if kind == "indexed":
            labels = binding.get("index_keys")
            if labels is None:
                labels = [
                    r[binding["index_key"]]
                    for r in self.tables[binding["index_from_table"]]
                ]
            label = row[binding["match_field"]]
            require(label in labels, "INVALID_CONTENT", 422)
            return self.read(binding["source"])[labels.index(label)]
        if kind == "join":
            records = [
                r
                for r in self.read(binding["source"])
                if all(r[k] == row[k] for k in binding["match_keys"])
            ]
            require(len(records) <= 1, "INVALID_CONTENT", 422)
            return records[0][binding["field"]] if records else None
        raise ValueError(f"Unsupported public calculation binding {kind}")


def _row_id(binding, row):
    if "row_id_keys" in binding:
        identity = [row[key] for key in binding["row_id_keys"]]
    else:
        identity = row[binding["row_id_key"]]
        if binding.get("row_id_transform") == "identity":
            validate(SCHEMAS["Key"], identity)
            return identity
        if binding.get("row_id_transform") == "content_id_before_separator":
            identity = identity.split(" · ", 1)[0]
        if binding.get("row_id_transform") == "token_bin_prefix_before_sample_count":
            identity = identity.split(" (", 1)[0].split(" · ", 1)[0]
    return "r_" + digest(identity)[:32]


def _records(binding, values):
    kind = binding["kind"]
    if kind == "mapped_rows":
        return [
            (r["id"], {k: values.read(v) for k, v in r["values"].items()})
            for r in binding["rows"]
            if "when_exists" not in r or values.read(r["when_exists"]) is not None
        ]
    if kind == "concat":
        return [
            pair for source in binding["sources"] for pair in _records(source, values)
        ]
    if kind == "choose_table":
        source = (
            binding["when_true"]
            if values.read(binding["condition"])
            else binding["otherwise"]
        )
        records = [
            {**r, **{k: r[v] for k, v in source.get("aliases", {}).items()}}
            for r in values.tables[source["table"]]
        ]
    elif kind == "table":
        records = values.tables[binding["table"]]
    elif kind == "rows":
        records = values.read(binding["source"])
    elif kind == "watchlist_scope":
        records = [
            {"company": c, "theme": t, "status": "검토 대상"}
            for c, t in values.result["scope"][binding["parameter"]]
        ]
    elif kind == "derived" and binding["op"] == "transpose_reach":
        dates, representatives = [values.read(source) for source in binding["source"]]
        records = [
            {"booth": r[binding.get("label_key", "label")], "date": d, "reach": v}
            for r in representatives
            for d, v in zip(dates, r["raw_values"], strict=True)
            if v is not None
        ]
    elif kind == "nested_rows" and "rows_field" in binding:
        pairs = []
        parents = values.read(binding["source"])
        include_parent_label = (
            binding.get("category_parent_prefix") != "when_multiple" or len(parents) > 1
        )
        for parent in parents:
            for child in parent[binding["rows_field"]]:
                identity = [parent[k] for k in binding["parent_keys"]] + [
                    child[k] for k in binding["child_keys"]
                ]
                child_key = binding["child_keys"][0]
                pairs.append(
                    (
                        "r_" + digest(identity)[:32],
                        {
                            **child,
                            **(
                                {
                                    "parent_row_id": _row_id(
                                        binding["parent_row_identity"], parent
                                    )
                                }
                                if "parent_row_identity" in binding
                                else {}
                            ),
                            "candidate_date": parent["date"],
                            "category": (
                                str(parent["date"]) + " / "
                                if include_parent_label
                                else ""
                            )
                            + str(child[child_key]),
                        },
                    )
                )
        return pairs
    elif kind == "nested_rows" and "child_key" in binding:
        records = [
            {**parent, **child}
            for parent in values.read(binding["source"])
            for child in parent[binding["child_key"]]
        ]
    else:
        raise ValueError(f"Unsupported public calculation row mapping {kind}")
    if "filter_by_scope" in binding:
        selected = {
            tuple(pair) for pair in values.result["scope"][binding["filter_by_scope"]]
        }
        records = [r for r in records if (r["company"], r["theme"]) in selected]
    if "filter" in binding:
        where = binding["filter"]
        records = [r for r in records if r[where["column"]] == where["equals"]]
    return [(_row_id(binding, row), row) for row in records[: binding.get("limit")]]


def _rows(binding, values, evidence_id):
    rows = {}
    dynamic = binding.get("dynamic_columns")
    extra_columns = (
        {row[dynamic["id_key"]]: row for row in values.read(dynamic["source"])}
        if dynamic
        else {}
    )
    for key, row in _records(binding, values):
        cells = {}
        for name, col in binding["columns"].items():
            source = col["source"]
            if name in binding.get("derived_columns", {}) and isinstance(
                binding["derived_columns"][name], dict
            ):
                value = values.read(binding["derived_columns"][name], row)
            elif isinstance(source, dict):
                value = values.read(source, row)
            else:
                value = row
                for key_part in source.split("."):
                    value = value[key_part]
            cells[name] = _scalar(value, col["type"], col["unit"], evidence_id)
        for name in extra_columns:
            require(name not in cells, "INVALID_CONTENT", 422)
            cells[name] = _scalar(
                row.get(name), dynamic["type"], dynamic["unit"], evidence_id
            )
        if binding.get("unique_rows") and rows.get(key) == cells:
            continue
        require(key not in rows, "INVALID_CONTENT", 422)
        rows[key] = cells
    return {"order": list(rows), "rows": rows}


def locked_fields(
    definition: dict, mapping: dict, result: dict, evidence_ids: dict
) -> dict:
    sections = result["sections"]
    values = ReportValues(
        result,
        {(s["id"], m["id"]): m["value"] for s in sections for m in s["metrics"]},
        {t["id"]: t["rows"] for s in sections for t in s["tables"]},
    )
    facts = {}
    for field in definition["fields"]:
        if field["origin"] != "facts":
            continue
        key = field["field_id"]
        binding = mapping[key]
        if extensions := binding.get("extension_columns"):
            # Only the registered schema opts into additional locked measurements.
            row_type = definition["facts_schema"]["properties"][key]["properties"][
                "rows"
            ]
            declared = next(iter(row_type["patternProperties"].values()))["properties"]
            extra = {name: col for name, col in extensions.items() if name in declared}
            binding = {**binding, "columns": {**binding["columns"], **extra}}
        proof = evidence_ids.get(key, evidence_ids["default"])
        facts[key] = (
            _rows(binding, values, proof)
            if field["value_type"] == "rows"
            else _scalar(
                values.read(binding), field["value_type"], field["unit"], proof
            )
        )
    return facts
