"""Register and run D05-01 with the existing private report PDF workflow."""

import hashlib
import json
from io import BytesIO
from os import environ
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest
from pypdf import PdfReader

from app.use_cases.public_flow_templates import register_verified
from tests.test_poc_company import company_case
from tests.test_poc_learning import DEFINITION, ROLE, SAMPLE
from tests.test_poc_registered_calculation import FIXTURES
from tests.test_public_flow_template import _export, _generate_report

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


@pytest.mark.parametrize(
    "bundled",
    [
        False,
        pytest.param(
            True,
            marks=pytest.mark.skipif(
                "HAEJWO_POC_D05_HANDOFF" not in environ,
                reason="handoff dataset is opt-in",
            ),
            id="handoff",
        ),
    ],
)
def test_교육_양식의_주간_가변_표를_생성하고_서버_PDF로_내보낸다(
    company_case, tmp_path, bundled
):
    request, _, runtime = company_case
    definition = (
        json.loads(Path(environ["HAEJWO_POC_D05_DEFINITION"]).read_bytes())
        if bundled and "HAEJWO_POC_D05_DEFINITION" in environ
        else DEFINITION
    )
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
    if bundled:
        handoff = Path(environ["HAEJWO_POC_D05_HANDOFF"])
        with ZipFile(handoff / "reference/datasets.zip") as archive:
            source = archive.read("D05/smartwork_edu_events_clean.csv")
        original = (handoff / "templates/reference/D05-01/original.pdf").read_bytes()
        catalog = json.loads((handoff / "templates/catalog_policy.json").read_bytes())
        expected = dict(
            zip(
                TARGETS,
                (89013, 12108, 733, 2421, "6.053848695078", "43", 5),
                strict=True,
            )
        )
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
        reference_layout=bundled,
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
    if bundled:
        chart = next(
            block
            for block in revision["document"]["blocks"]
            if block["kind"] == "chart"
        )
        svg = ET.fromstring(chart["chart_svg"])
        assert svg.tag.endswith("svg")
        assert "주별 학습 이용량" in svg.find("{http://www.w3.org/2000/svg}title").text
    assert {key: facts[key]["value"] for key in TARGETS[:-1]} == {
        key: expected[key] for key in TARGETS[:-1]
    }
    assert len(facts["weeks"]["order"]) == 5
    pdf, digest = _export(request, runtime, report_id, run_id, revision["id"])
    assert hashlib.sha256(pdf).hexdigest() == digest
    if bundled:
        pdf_text = "\n".join(
            page.extract_text() for page in PdfReader(BytesIO(pdf)).pages
        )
        assert pdf_text.count("주별 학습 이용량") == 2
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
    if bundled and "HAEJWO_POC_D05_EVIDENCE" in environ:
        evidence = Path(environ["HAEJWO_POC_D05_EVIDENCE"])
        evidence.mkdir(parents=True, exist_ok=True)
        (evidence / "generated.pdf").write_bytes(pdf)
        (evidence / "facts.json").write_text(
            json.dumps(
                {
                    "facts": facts,
                    "march_weeks": empty_facts["weeks"]["order"],
                    "source_sha256": hashlib.sha256(source).hexdigest(),
                    "pdf_sha256": digest,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
