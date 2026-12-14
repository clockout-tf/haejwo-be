"""Offline source checks for monthly and quarterly audit KPI support values."""

import json
import os
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from app.modules.report.audit_risk import _measure
from app.use_cases.public_flow_templates import _case_sources, compute


@pytest.fixture
def catalog():
    path = os.environ.get("HAEJWO_PREPARED_PUBLIC_CATALOG")
    if not path:
        pytest.skip("optional offline catalog absent")
    return Path(path)


def evaluate(catalog, key, scope, start, end, *, legacy=False):
    folder = catalog / key
    path = folder / "definition.json"
    if legacy:
        path = Path(os.environ["HAEJWO_LEGACY_DEFINITIONS"]) / f"{key}.json"
    definition = json.loads(path.read_text())
    case = json.loads((folder / "cases.json").read_text())[0]
    return compute(
        definition,
        _case_sources(definition, case, folder),
        scope,
        datetime.fromisoformat(start),
        datetime.fromisoformat(end),
        analysis_at=datetime(2026, 1, 1, tzinfo=UTC),
    ).facts


def test_monthly_supplements_distinguish_anomalous_users_and_preserve_old_schema(
    catalog,
):
    scope = {"month": "2025-06"}
    start, end = "2025-06-01T00:00:00+09:00", "2025-07-01T00:00:00+09:00"
    result = evaluate(catalog, "D10-03", scope, start, end)
    assert result["risk_delta_previous"]["value"] == "-1.7"
    assert result["anomaly_user_count"]["value"] == 224
    assert result["unique_users"]["value"] == 1200
    assert result["important_privilege_success"]["value"] == 13
    assert Decimal(result["anomaly_rate"]["value"]) == Decimal("4.427863739221")
    legacy = evaluate(catalog, "D10-03", scope, start, end, legacy=True)
    assert set(result) - set(legacy) == {
        "anomaly_user_count",
        "risk_delta_previous",
        "important_privilege_success",
    }
    assert all(result[name] == value for name, value in legacy.items())


def test_quarter_supplements_use_previous_quarter_and_handle_no_prior_data(catalog):
    result = evaluate(
        catalog,
        "D10-04",
        {"quarter": "2025-Q2"},
        "2025-04-01T00:00:00+09:00",
        "2025-07-01T00:00:00+09:00",
    )
    assert result["anomaly_user_count"]["value"] == 595
    assert result["important_privilege_success"]["value"] == 31
    assert abs(
        Decimal(result["anomaly_rate"]["value"]) - Decimal(2439) * 100 / 50402
    ) < Decimal("0.000000001")
    assert round(Decimal(result["risk_delta_previous"]["value"]), 1) == Decimal("-1.2")
    first = evaluate(
        catalog,
        "D10-04",
        {"quarter": "2025-Q1"},
        "2025-01-01T00:00:00+09:00",
        "2025-04-01T00:00:00+09:00",
    )
    assert first["risk_delta_previous"]["value"] is None
    assert first["risk_delta_previous"]["status"] == "not_observed"


def test_anomalous_users_are_distinct_and_high_resource_is_required():
    logs = [
        {
            "request_id": identity,
            "timestamp": datetime(2025, 6, 1, 10, minute),
            "user_id": user,
            "resource_id": resource,
            "result": "Success",
            "ip_address": "127.0.0.1",
        }
        for minute, (identity, user, resource) in enumerate(
            [
                ("a", "u1", "high"),
                ("b", "u1", "low"),
                ("c", "u2", "high"),
                ("d", "u3", "high"),
            ]
        )
    ]
    labels = {
        "a": "privilege_escalation",
        "b": "privilege_escalation",
        "c": "after_hours_access",
        "d": "normal",
    }
    resources = {
        "high": {"criticality": "high", "resource_type": "app"},
        "low": {"criticality": "low", "resource_type": "app"},
    }
    summary = _measure(
        logs, labels, resources, date(2025, 6, 1), date(2025, 7, 1)
    ).summarize()
    assert summary["unique_users"] == 3
    assert summary["anomaly_user_count"] == 2
    assert summary["important_success"] == 2
    assert summary["important_privilege_success"] == 1
