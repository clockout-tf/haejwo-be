"""Run D06-02 through the existing CLI, workflow, evidence and PDF worker."""

import hashlib
import json
import sys
from io import BytesIO
from os import environ
from pathlib import Path
from zipfile import ZipFile

import pytest
from pypdf import PdfReader

from app.platform.database.store import UnitOfWork
from app.workers.engine import execute
from scripts.register_template import main
from tests.test_poc_company import company_case
from tests.test_poc_exhibition import DEFINITION, END, START
from tests.test_poc_registered_calculation import FIXTURES, _call, _upload
from tests.test_public_flow_template import _export

__all__ = ["company_case"]

ROLES = [role["id"] for role in DEFINITION["calculation_plan"]["input_roles"]]
OBSERVED_FIELDS = (
    "unique_devices",
    "entrance_devices",
    "reach_pct",
    "total_visits",
    "valid_dwell_visits",
    "mean_dwell_min",
    "dwell_ge_5min_pct",
    "same_day_revisit_pct",
)
POSITIONS = b"log_id,timestamp,device_id,zone_id,event_type,collector_id\n"
ZONES = b"zone_id,zone_name,booth_name,zone_type,collector_id\n"
COLLECTORS = b"collector_id,zone_id,collector_type\n"
SCOPE = {"zone_id": "ZONE_005"}
PERIOD = {"period_start": START.isoformat(), "period_end": END.isoformat()}


def _site(with_entrance: bool) -> dict:
    visits = POSITIONS + (
        b"1,2025-09-01 10:00:00,a,ZONE_005,ENTER,CB\n"
        b"2,2025-09-01 10:05:00,a,ZONE_005,LEAVE,CB\n"
    )
    if with_entrance:
        visits += b"3,2025-09-01 09:59:00,a,E,ENTER,CE\n"
    return {
        ROLES[0]: visits,
        ROLES[1]: ZONES
        + b"ZONE_005,fixture booth,fixture booth,BOOTH,CB\nE,entrance,entrance,ENTRANCE,CE\n",
        ROLES[2]: COLLECTORS + b"CB,ZONE_005,WiFi_AP\nCE,E,WiFi_AP\n",
    }


def _expected(with_entrance: bool) -> dict:
    return dict(
        zip(
            OBSERVED_FIELDS,
            (
                1,
                int(with_entrance),
                "100" if with_entrance else None,
                1,
                1,
                "5",
                "100",
                "0",
            ),
            strict=True,
        )
    )


@pytest.mark.parametrize(
    "bundled",
    [
        False,
        pytest.param(
            True,
            marks=pytest.mark.skipif(
                "HAEJWO_POC_D06_HANDOFF" not in environ,
                reason="handoff dataset is opt-in",
            ),
            id="handoff",
        ),
    ],
)
def test_공용_부스_양식의_세_원자료를_생성하고_서버_그래프_PDF로_출력한다(
    company_case, tmp_path, monkeypatch, capsys, bundled
):
    request, _, runtime = company_case
    definition = FIXTURES / "D06-02-definition.json"
    original = FIXTURES / "blank-weekly.pdf"
    policy = tmp_path / "catalog.json"
    policy.write_text(
        json.dumps(
            {
                "templates": [
                    {
                        "template_key": "D06-02",
                        "catalog_visibility": "official",
                        "pdf_sha256": hashlib.sha256(original.read_bytes()).hexdigest(),
                    }
                ]
            }
        )
    )
    records, expected = _site(True), _expected(True)
    if bundled:
        handoff = Path(environ["HAEJWO_POC_D06_HANDOFF"])
        # Use the current registered definition with the original PDF, policy and data.
        original = handoff / "templates/reference/D06-02/original.pdf"
        policy = handoff / "templates/catalog_policy.json"
        with ZipFile(handoff / "reference/datasets.zip") as archive:
            records = {role: archive.read(f"D06/{role}.csv") for role in ROLES}
        oracle = json.loads(
            (handoff / "verification/reference_oracles.json").read_bytes()
        )["values"]["D06-02"]
        expected = {key: oracle[key] for key in OBSERVED_FIELDS}
    cases = []
    for name, inputs, observed in (
        ("actual", records, expected),
        ("no_entrance", _site(False), _expected(False)),
    ):
        files = {}
        for role, data in inputs.items():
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
    cases_file = tmp_path / "flow-cases.json"
    cases_file.write_text(json.dumps(cases))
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
        str(definition),
        "--apply-approved",
        "--flow-pdf",
        str(original),
        "--catalog-policy",
        str(policy),
        "--flow-cases",
        str(cases_file),
    ]
    if bundled:
        arguments.append("--reference-layout")
    monkeypatch.setattr(sys, "argv", arguments)
    main()
    template_id = json.loads(capsys.readouterr().out)["id"]
    report_id, run_id, revision = _generate_with_roles(
        request, runtime, template_id, records, SCOPE, PERIOD
    )
    data = revision["body"]["data"]
    facts = data["facts"]
    assert {key: facts[key]["value"] for key in expected} == expected
    assert (
        len(
            data["provenance"][facts["reach_pct"]["evidence_ids"][0]][
                "input_version_ids"
            ]
        )
        == 3
    )
    pdf, digest = _export(request, runtime, report_id, run_id, revision["id"])
    pages = [page.extract_text() for page in PdfReader(BytesIO(pdf)).pages]
    text = "\n".join(pages)
    assert (
        "시간대별 방문 횟수" in text
        and "체류시간 분포" in text
        and "일자별 도달률 추이" in text
    )
    daily_chart = next(
        block
        for block in json.loads(definition.read_bytes())["document_spec"]["blocks"]
        if block["id"] == "daily_peer"
    )
    peer_label = daily_chart["series_labels"][1]
    assert any(
        "일자별 도달률 추이" in page and "09-07" in page and peer_label in page
        for page in pages
    ), "일자별 그래프 제목이 그래프와 다른 페이지에 남았습니다."
    if bundled:
        assert facts["zone_name"]["value"] in text
        assert "구역명" not in text
        assert "참가기업용 부스 성과 리포트" in text
    assert hashlib.sha256(pdf).hexdigest() == digest
    if bundled and "HAEJWO_POC_D06_EVIDENCE" in environ:
        evidence = Path(environ["HAEJWO_POC_D06_EVIDENCE"])
        evidence.mkdir(parents=True, exist_ok=True)
        (evidence / "generated.pdf").write_bytes(pdf)
        (evidence / "facts.json").write_text(
            json.dumps(
                {
                    "facts": facts,
                    "source_sha256": {
                        role: hashlib.sha256(data).hexdigest()
                        for role, data in records.items()
                    },
                    "pdf_sha256": digest,
                },
                ensure_ascii=False,
                indent=2,
            )
        )


def _generate_with_roles(request, runtime, template_id, records, scope, period):
    work = _call(
        request,
        "POST",
        "/workflows",
        201,
        json={
            "template_id": template_id,
            "input_modes": ["direct"],
            "source_ids": [],
            "work_context": {"kind": "personal"},
            "completion_policy": "private_finalize",
            "scope_values": scope,
            **period,
        },
    )
    run_id = work["run"]["id"]
    assert [role["id"] for role in work["run"]["calculation_input_roles"]] == list(
        records
    )
    for role, data in records.items():
        filename = f"{role}.csv"
        item = _call(
            request,
            "POST",
            f"/runs/{run_id}/inputs",
            201,
            json={
                "source_kind": "direct",
                "client_filename": filename,
                "role_id": role,
            },
        )
        upload = _upload(
            request,
            {
                "purpose": "input",
                "run_id": run_id,
                "input_id": item["id"],
                "filename": filename,
                "media_type": "text/csv",
            },
            data,
        )
        _call(
            request,
            "POST",
            f"/inputs/{item['id']}/upload",
            202,
            json={"upload_id": upload},
        )
        with runtime.engine.begin() as connection:
            job = UnitOfWork(connection).one(
                "jobs", kind="extract_document", target_id=item["id"]
            )
        assert execute(runtime, job["id"]), role
    _call(
        request,
        "POST",
        f"/runs/{run_id}/input-selection/complete",
        200,
        json={"input_modes": ["direct"]},
    )
    for kind in ("generate_report", "check_report"):
        with runtime.engine.begin() as connection:
            job = UnitOfWork(connection).one("jobs", kind=kind, run_id=run_id)
        assert execute(runtime, job["id"]), kind
    work_id = work["workflow"]["id"]
    report_id = _call(request, "GET", f"/workflows/{work_id}", 200)["latest_report_id"]
    revision = _call(request, "GET", f"/reports/{report_id}", 200)["current_revision"]
    return report_id, run_id, revision
