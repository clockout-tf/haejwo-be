"""FinOps monetary facts retain ledger precision until presentation."""

import csv
import json
from copy import deepcopy
from datetime import UTC, datetime
from decimal import Decimal
from io import StringIO
from pathlib import Path
from uuid import UUID

import pytest

from app.modules.report.calculations import PreparedInput
from app.modules.report.domain_calculations import compute
from app.modules.report.numeric_display import format_numeric_value
from app.modules.report.public_calculations.finops_comparison import service_comparison
from app.modules.report.public_calculations.finops_precision import precision_mode
from app.modules.report.public_calculations.finops_variants import _money_units

DEFINITION = json.loads(
    (Path(__file__).parent / "fixtures/reports/D11-03-definition.json").read_text()
)


def csv_bytes(role, values):
    buffer = StringIO()
    writer = csv.DictWriter(
        buffer, fieldnames=[item["name"] for item in role["columns"]]
    )
    writer.writeheader()
    writer.writerow(values)
    return buffer.getvalue().encode()


def calculate(amount, version=2):
    definition = deepcopy(DEFINITION)
    definition["calculation_plan"]["rule_version"] = version
    common = {
        "usage_date": "2025-01-02",
        "invoice_month": "2025-01",
        "account_id": "account",
        "project_id": "project",
        "service": "CloudStorage",
        "region": "region",
        "tag_team": "team",
        "tag_env": "Prod",
    }
    raw = {
        **common,
        "line_item_id": "item",
        "sku": "standard",
        "usage_amount": "1",
        "cost": amount,
        "resource_id": "resource",
    }
    mart = {**common, "total_cost": amount, "line_item_count": "1"}
    sources = [
        PreparedInput(role["id"], str(UUID(int=index)), "csv", csv_bytes(role, values))
        for index, (role, values) in enumerate(
            zip(
                definition["calculation_plan"]["input_roles"], (raw, mart), strict=True
            ),
            1,
        )
    ]
    return compute(
        definition,
        sources,
        {"month": "2025-01"},
        datetime.fromisoformat("2025-01-01T00:00:00+09:00"),
        datetime.fromisoformat("2025-02-01T00:00:00+09:00"),
        analysis_at=datetime(2025, 2, 1, tzinfo=UTC),
    )


@pytest.mark.parametrize(
    ("amount", "rendered"),
    [("1.0499", "1"), ("1.0500", "1.1"), ("100000000000.0001", "100000000000")],
)
def test_원장_소수_네자리를_보존하고_표시할_때만_반올림한다(amount, rendered):
    calculated = calculate(amount)
    facts = calculated.facts
    pool = facts["cost_pools"]
    storage = next(
        row
        for row in pool["rows"].values()
        if row["label"]["value"] == "standard 스토리지"
    )
    assert Decimal(storage["cost"]["value"]) == Decimal(amount)
    assert format_numeric_value(storage["cost"]["value"]) == rendered
    assert Decimal(facts["assumed_saving"]["value"]) == Decimal(amount) * Decimal("0.1")
    assert set(storage["cost"]["evidence_ids"]) <= calculated.provenance.keys()


def test_상세_원가_계산은_중간_반올림하지_않는다():
    with precision_mode(2):
        assert _money_units(Decimal("10499")) == Decimal("1.0499")
        assert format_numeric_value(_money_units(Decimal("10499"))) == "1"


def test_전월_비교_원가도_정밀도를_유지한다():
    import polars as pl

    raw = pl.DataFrame(
        {
            "_month": ["2024-12", "2025-01"],
            "service": ["CloudStorage", "CloudStorage"],
            "_cost_units": [10499, 10450],
        }
    )
    with precision_mode(2):
        comparison = service_comparison(raw, "2025-01")
    row = comparison["rows"][0]
    assert row["previous"] == Decimal("1.0499")
    assert row["current"] == Decimal("1.045")
    assert row["delta"] == Decimal("-0.0049")


def test_이전_정의는_기존_2자리_계산을_유지한다():
    legacy = calculate("1.0499", version=1)
    current = calculate("1.0499", version=2)

    def storage_cost(result):
        row = next(
            row
            for row in result.facts["cost_pools"]["rows"].values()
            if row["label"]["value"] == "standard 스토리지"
        )
        return row["cost"]["value"]

    assert storage_cost(legacy) == "1.05"
    assert storage_cost(current) == "1.0499"
    assert all(proof["rule_version"] == 1 for proof in legacy.provenance.values())
    assert all(proof["rule_version"] == 2 for proof in current.provenance.values())
