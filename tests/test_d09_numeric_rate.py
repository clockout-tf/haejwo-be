"""The existing interruption-rate fact is a numeric percent."""

import json
from pathlib import Path

from app.modules.report.public_calculations.bindings import locked_fields
from app.modules.report.public_calculations.calculation import definition_binding


def test_existing_suspected_rate_is_decimal_percent_and_retains_missing_status():
    path = Path(__file__).parent / "fixtures/reports/D09-01-definition.json"
    definition = json.loads(path.read_text())
    field = next(
        field for field in definition["fields"] if field["field_id"] == "suspected_rate"
    )
    assert (field["origin"], field["value_type"], field["unit"]) == (
        "facts",
        "decimal",
        "percent",
    )
    for value in (12.3, None):
        result = {
            "sections": [
                {
                    "id": "overview",
                    "metrics": [{"id": "suspected", "value": value}],
                    "tables": [],
                }
            ]
        }
        facts = locked_fields(
            {"fields": [field]},
            definition_binding("D09-01")["fields"],
            result,
            {"default": "proof"},
        )
        assert facts["suspected_rate"]["value"] == (
            "12.3" if value is not None else None
        )
        assert facts["suspected_rate"]["status"] == (
            "available" if value is not None else "not_observed"
        )
