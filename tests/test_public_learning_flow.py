"""Register and run D05-01 with the existing private report PDF workflow."""

import hashlib
import json

from app.use_cases.public_flow_templates import register_verified
from tests.test_company_workflows import company_case
from tests.test_learning_metrics import DEFINITION, ROLE, SAMPLE
from tests.test_public_flow_template import _export, _generate_report
from tests.test_registered_calculation import FIXTURES

__all__ = ["company_case"]

JANUARY = {
    "period_start": "2025-01-01T00:00:00+09:00",
    "period_end": "2025-02-01T00:00:00+09:00",
}
MARCH = {
    "period_start": "2025-03-01T00:00:00+09:00",
    "period_end": "2025-04-01T00:00:00+09:00",
}
TARGETS = (
    "event_count",
    "sessions",
    "completed_sessions",
    "active_users",
    "completion_rate",
    "median_dwell_min",
    "week_rows",
)


def test_교육_양식의_주간_가변_표를_생성하고_서버_PDF로_내보낸다(
    company_case, tmp_path
):
    request, _, runtime = company_case
    definition = DEFINITION
    role = definition["calculation_plan"]["input_roles"][0]["id"]
    original = (FIXTURES / "blank-weekly.pdf").read_bytes()
    catalog = {
        "templates": [
            {
                "template_key": "D05-01",
                "catalog_visibility": "official",
                "pdf_sha256": hashlib.sha256(original).hexdigest(),
            }
        ]
    }
    source = SAMPLE
    expected = dict(zip(TARGETS, (3, 2, 1, 2, "50", "5", 5), strict=True))
    (tmp_path / "source.csv").write_bytes(source)
    cases = tmp_path / "cases.json"
    cases.write_text(
        json.dumps(
            [
                {
                    "id": "january",
                    "scope_values": {"month": "2025-01"},
                    **JANUARY,
                    "source": "source.csv",
                    "expected": expected,
                },
                {
                    "id": "march",
                    "scope_values": {"month": "2025-03"},
                    **MARCH,
                    "source": "source.csv",
                    "expected": dict(
                        zip(TARGETS, (0, 0, 0, 0, None, None, 6), strict=True)
                    ),
                },
            ]
        )
    )
    template = register_verified(
        runtime,
        definition,
        original,
        catalog,
        cases,
        version=1,
    )
    report_id, run_id, revision = _generate_report(
        request,
        runtime,
        template["id"],
        source,
        scope={"month": "2025-01"},
        period=JANUARY,
        role=role,
        filename="events.csv",
        media="text/csv",
    )
    facts = revision["body"]["data"]["facts"]
    assert {key: facts[key]["value"] for key in TARGETS[:-1]} == {
        key: expected[key] for key in TARGETS[:-1]
    }
    assert len(facts["weeks"]["order"]) == 5
    pdf, digest = _export(request, runtime, report_id, run_id, revision["id"])
    assert hashlib.sha256(pdf).hexdigest() == digest
    _, _, empty = _generate_report(
        request,
        runtime,
        template["id"],
        source,
        scope={"month": "2025-03"},
        period=MARCH,
        role=ROLE,
        filename="events.csv",
        media="text/csv",
    )
    empty_facts = empty["body"]["data"]["facts"]
    assert len(empty_facts["weeks"]["order"]) == 6
    assert empty_facts["event_count"]["value"] == 0
    assert empty_facts["completion_rate"]["status"] == "not_observed"
