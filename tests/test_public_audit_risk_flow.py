"""D10-03 approved registration and actual typed output on the normal worker."""

import hashlib
import json
import sys
from os import environ
from pathlib import Path
from zipfile import ZipFile

import pytest

from scripts.register_template import main
from tests.test_poc_audit_risk import PERIOD, ROLES, SCOPE, sample
from tests.test_poc_company import company_case
from tests.test_poc_registered_calculation import FIXTURES
from tests.test_public_exhibition_flow import _generate_with_roles
from tests.test_public_flow_template import _export

__all__ = ["company_case"]

FIELDS = (
    "access_count",
    "anomaly_count",
    "anomaly_rate",
    "avg_daily_risk",
    "observed_days",
    "important_success",
    "unique_users",
)


@pytest.mark.parametrize(
    "bundled",
    [
        False,
        pytest.param(
            True,
            marks=pytest.mark.skipif(
                "HAEJWO_POC_D10_HANDOFF" not in environ,
                reason="handoff dataset is opt-in",
            ),
            id="handoff",
        ),
    ],
)
def test_월간_감사_양식이_4개_자료를_결합해서_일별_위험과_서버_PDF를_생성한다(
    company_case,
    tmp_path,
    bundled,
    monkeypatch,
    capsys,
):
    request, _, runtime = company_case
    original = (FIXTURES / "blank-weekly.pdf").read_bytes()
    catalog = {
        "templates": [
            {
                "template_key": "D10-03",
                "catalog_visibility": "official",
                "pdf_sha256": hashlib.sha256(original).hexdigest(),
            }
        ]
    }
    sources = sample()
    expected = dict(zip(FIELDS, (7, 6, "85.714285714286", "34", 1, 2, 1), strict=True))
    if bundled:
        handoff = Path(environ["HAEJWO_POC_D10_HANDOFF"])
        with ZipFile(handoff / "reference/datasets.zip") as archive:
            sources = {role: archive.read(f"D10/{role}.csv") for role in ROLES}
        original = (handoff / "templates/reference/D10-03/original.pdf").read_bytes()
        catalog = json.loads((handoff / "templates/catalog_policy.json").read_bytes())
        oracle = json.loads(
            (handoff / "verification/reference_oracles.json").read_bytes()
        )["values"]["D10-03"]
        expected = {key: oracle[key] for key in FIELDS}
    cases = []
    for name, records, observed in (
        ("period", sources, expected),
        (
            "empty",
            sample(no_access=True),
            dict(zip(FIELDS, (0, 0, None, None, 0, 0, 0), strict=True)),
        ),
    ):
        files = {}
        for role, data in records.items():
            filename = f"{name}-{role}.csv"
            (tmp_path / filename).write_bytes(data)
            files[role] = filename
        cases.append(
            {
                "id": name,
                "scope_values": SCOPE,
                **PERIOD,
                "sources": files,
                "expected": observed,
            }
        )
    case_file = tmp_path / "cases.json"
    case_file.write_text(json.dumps(cases))
    definition_file = FIXTURES / "D10-03-definition.json"
    original_file = tmp_path / "original.pdf"
    original_file.write_bytes(original)
    policy_file = tmp_path / "catalog.json"
    policy_file.write_text(json.dumps(catalog))
    config = runtime.config
    for name, value in {
        "DATABASE_URL": config.database_url,
        "APP_ENV": "test",
        "USE_TEST_ADAPTERS": "true",
        "DOCUMENT_INDEX_BACKEND": "memory",
        "STORAGE_DIR": config.storage_dir,
        "PDF_FONT_REGULAR": config.pdf_font_regular,
        "PDF_FONT_BOLD": config.pdf_font_bold,
    }.items():
        monkeypatch.setenv(name, str(value))
    arguments = [
        "register_template",
        str(definition_file),
        "--apply-approved",
        "--flow-pdf",
        str(original_file),
        "--catalog-policy",
        str(policy_file),
        "--flow-cases",
        str(case_file),
    ]
    if bundled:
        arguments.append("--reference-layout")
    monkeypatch.setattr(sys, "argv", arguments)
    main()
    template = json.loads(capsys.readouterr().out)
    report_id, run_id, revision = _generate_with_roles(
        request, runtime, template["id"], sources, SCOPE, PERIOD
    )
    result = revision["body"]["data"]
    facts = result["facts"]
    assert {key: facts[key]["value"] for key in FIELDS} == expected
    assert (
        len(
            result["provenance"][facts["anomaly_rate"]["evidence_ids"][0]][
                "input_version_ids"
            ]
        )
        == 4
    )
    assert len(facts["daily_risk"]["order"]) == 30
    pdf, digest = _export(request, runtime, report_id, run_id, revision["id"])
    assert hashlib.sha256(pdf).hexdigest() == digest
    if bundled and "HAEJWO_POC_D10_EVIDENCE" in environ:
        evidence = Path(environ["HAEJWO_POC_D10_EVIDENCE"])
        evidence.mkdir(parents=True, exist_ok=True)
        (evidence / "generated.pdf").write_bytes(pdf)
        (evidence / "facts.json").write_text(
            json.dumps(
                {
                    "facts": facts,
                    "source_sha256": {
                        role: hashlib.sha256(data).hexdigest()
                        for role, data in sources.items()
                    },
                    "pdf_sha256": digest,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
