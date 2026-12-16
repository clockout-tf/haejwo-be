"""A verified domain template follows the existing product entry points."""

import hashlib
import json
import sys
from copy import deepcopy
from io import BytesIO
from pathlib import Path

import pdfplumber
import pytest
from pypdf import PdfReader

import scripts.register_template as template_cli
from app import bootstrap
from app.modules.report.bound_document import _format
from app.modules.report.flow_print_layout import repeat_table_instance_id
from app.modules.report.service import _flow_output_snapshot, render_outputs
from app.platform.database.store import UnitOfWork, create_engine
from app.use_cases.public_flow_templates import register_verified
from app.workers.engine import execute
from scripts.register_template import main
from tests.test_company_workflows import company_case
from tests.test_registered_calculation import FIXTURES, _call, _upload

__all__ = ["company_case"]

SCOPE = {"report_date": "2025-02-10"}
PERIOD = {
    "period_start": "2025-02-03T00:00:00+09:00",
    "period_end": "2025-02-10T00:00:00+09:00",
}


def _records() -> list[dict]:
    return [
        {
            "doc_id": key,
            "publish_time": time,
            "title": "가상 주간 이슈",
            "raw_text": "투자 판단 측면에서는 '중립 의견 유지' 의견이 제시된다.",
            "summary_text": "원자료 요약",
            "pdf_filename": f"{key}_가상기업_AI.pdf",
        }
        for key, time in (
            ("DOC_0001", "2025-02-03 00:00:00"),
            ("DOC_0002", "2025-02-09 23:59:59"),
            ("DOC_0003", "2025-02-10 00:00:00"),
            ("DOC_0004", "2025-01-30 00:00:00"),
        )
    ]


def _fixture_layout_registry(monkeypatch, tmp_path, key, source):
    """Pair the shipped layout with a synthetic source in a test-only registry."""
    from app.modules.report import public_print_layout, server_print_layout

    registry = tmp_path / "layouts"
    registry.mkdir()
    source_hash = hashlib.sha256(source).hexdigest()
    for folder in (Path("."), Path("restored")):
        filename = folder / f"{key}.json"
        profile = json.loads(
            (public_print_layout._LAYOUT_DIRECTORY / filename).read_text()
        )
        assert (
            profile["source_sha256"]
            == public_print_layout.PUBLIC_LAYOUT_SOURCE_HASHES[key]
        )
        profile["source_sha256"] = source_hash
        target = registry / filename
        target.parent.mkdir(exist_ok=True)
        target.write_text(json.dumps(profile))
    entry = server_print_layout._PUBLIC_LAYOUT_REGISTRY.get(key)
    if entry:
        server = registry / "server"
        server.mkdir()
        filename = entry["file_name"]
        policy = json.loads(
            (server_print_layout._LAYOUT_DIRECTORY / filename).read_text()
        )
        assert policy["source_sha256"] == entry["source_sha256"]
        policy["source_sha256"] = source_hash
        (server / filename).write_text(json.dumps(policy))
        monkeypatch.setattr(server_print_layout, "_LAYOUT_DIRECTORY", server)
        monkeypatch.setitem(entry, "source_sha256", source_hash)
    monkeypatch.setattr(public_print_layout, "_LAYOUT_DIRECTORY", registry)
    monkeypatch.setitem(
        public_print_layout.PUBLIC_LAYOUT_SOURCE_HASHES, key, source_hash
    )


@pytest.mark.parametrize(
    ("install_requested_version", "request_succeeds"),
    [(False, False), (True, True)],
    ids=("요청버전-없음-거부", "v2-v3존재시-v2재등록-반환"),
)
def test_CLI는_요청한_공용_버전만_반환한다(
    company_case,
    tmp_path,
    monkeypatch,
    capsys,
    install_requested_version,
    request_succeeds,
):
    _, _, runtime = company_case
    source = FIXTURES / "blank-weekly.pdf"
    policy_path = tmp_path / "catalog.json"
    catalog = {
        "templates": [
            {
                "template_key": "D04-02",
                "catalog_visibility": "official",
                "pdf_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            }
        ]
    }
    policy_path.write_text(json.dumps(catalog))
    definition_path = FIXTURES / "D04-02-definition.json"
    definition = json.loads(definition_path.read_text())
    records = json.dumps(_records(), ensure_ascii=False).encode()
    (tmp_path / "selected.json").write_bytes(records)
    (tmp_path / "empty.json").write_text("[]")
    cases_path = tmp_path / "cases.json"
    cases_path.write_text(
        json.dumps(
            [
                {
                    "id": "boundary",
                    "scope_values": SCOPE,
                    **PERIOD,
                    "source": "selected.json",
                    "expected": {
                        "document_count": 2,
                        "previous_document_count": 1,
                        "document_ids": ["DOC_0001", "DOC_0002"],
                    },
                },
                {
                    "id": "empty",
                    "scope_values": SCOPE,
                    **PERIOD,
                    "source": "empty.json",
                    "expected": {
                        "document_count": 0,
                        "previous_document_count": 0,
                        "document_ids": [],
                    },
                },
            ]
        )
    )
    _fixture_layout_registry(monkeypatch, tmp_path, "D04-02", source.read_bytes())
    requested = None
    if install_requested_version:
        requested = register_verified(
            runtime,
            definition,
            source.read_bytes(),
            catalog,
            cases_path,
            version=2,
            reference_layout=True,
        )
    register_verified(
        runtime,
        definition,
        source.read_bytes(),
        catalog,
        cases_path,
        version=3,
        reference_layout=True,
    )
    monkeypatch.setattr(template_cli, "Config", lambda: runtime.config)
    monkeypatch.setattr(bootstrap, "Runtime", lambda _config: runtime)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "register_template",
            str(definition_path),
            "--apply-approved",
            "--flow-pdf",
            str(source),
            "--catalog-policy",
            str(policy_path),
            "--flow-cases",
            str(cases_path),
            "--flow-version",
            "2",
            "--reference-layout",
        ],
    )

    if request_succeeds:
        template_cli.main()
        output = json.loads(capsys.readouterr().out)
        assert output["version"] == 2
        assert output["id"] == requested["id"]
    else:
        with pytest.raises(SystemExit) as error:
            template_cli.main()

        assert error.value.code == 2
        assert "INVALID_STATE" in capsys.readouterr().err
    engine = create_engine(runtime.config.database_url)
    try:
        with engine.begin() as connection:
            versions = UnitOfWork(connection).rows(
                "report_templates", template_key="D04-02", owner_id=None
            )
        assert sorted(row["version"] for row in versions) == (
            [2, 3] if install_requested_version else [3]
        )
    finally:
        engine.dispose()


@pytest.mark.parametrize("with_layout", [False, True])
def test_검증된_공용_투자_양식을_CLI로_등록하고_Worker가_원자료를_계산한다(
    company_case, tmp_path, monkeypatch, capsys, with_layout
):
    request, users, runtime = company_case
    source = FIXTURES / "blank-weekly.pdf"
    policy = tmp_path / "catalog.json"
    policy.write_text(
        json.dumps(
            {
                "templates": [
                    {
                        "template_key": "D04-02",
                        "catalog_visibility": "official",
                        "pdf_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                    }
                ]
            }
        )
    )
    definition = FIXTURES / "D04-02-definition.json"
    records = json.dumps(_records(), ensure_ascii=False).encode()
    expected_ids = ["DOC_0001", "DOC_0002"]
    (tmp_path / "selected.json").write_bytes(records)
    (tmp_path / "empty.json").write_text("[]")
    cases = tmp_path / "cases.json"
    cases.write_text(
        json.dumps(
            [
                {
                    "id": "boundary",
                    "scope_values": SCOPE,
                    **PERIOD,
                    "source": "selected.json",
                    "expected": {
                        "document_count": len(expected_ids),
                        "previous_document_count": 1,
                        "document_ids": expected_ids,
                    },
                },
                {
                    "id": "empty",
                    "scope_values": SCOPE,
                    **PERIOD,
                    "source": "empty.json",
                    "expected": {
                        "document_count": 0,
                        "previous_document_count": 0,
                        "document_ids": [],
                    },
                },
            ]
        )
    )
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
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "register_template",
            str(definition),
            "--apply-approved",
            "--flow-pdf",
            str(source),
            "--catalog-policy",
            str(policy),
            "--flow-cases",
            str(cases),
        ],
    )
    main()
    template_id = json.loads(capsys.readouterr().out)["id"]
    if with_layout:
        prior_report, _, prior_revision = _generate_report(
            request,
            runtime,
            template_id,
            records,
            completion_policy="independent_review",
        )
        prior_pdf, prior_hash, approval_id = _approve_prior_version(
            request, runtime, prior_report, prior_revision["id"], users["bob"]
        )
        assert "print_layout" not in prior_revision["document"]
        # Preserve the original definition for the approved version. Only the
        # new version binds the current print layout to its matching definition.
        current_source = FIXTURES / "completed-weekly.pdf"
        catalog = json.loads(policy.read_text())
        catalog["templates"][0]["pdf_sha256"] = hashlib.sha256(
            current_source.read_bytes()
        ).hexdigest()
        policy.write_text(json.dumps(catalog))
        _fixture_layout_registry(
            monkeypatch, tmp_path, "D04-02", current_source.read_bytes()
        )
        registration = list(sys.argv)
        registration[registration.index("--flow-pdf") + 1] = str(current_source)
        monkeypatch.setattr(
            sys,
            "argv",
            [
                *registration,
                "--flow-version",
                "2",
                "--reference-layout",
            ],
        )
        main()
        printed_template = json.loads(capsys.readouterr().out)
        assert (
            printed_template["version"] == 2 and printed_template["id"] != template_id
        )
        template_id = printed_template["id"]
        original_report, original_run, original_revision = _generate_report(
            request, runtime, template_id, records
        )
        original_pdf, _ = _export(
            request, runtime, original_report, original_run, original_revision["id"]
        )
        assert (
            f"수록 기간의 신규 문서는 {len(expected_ids)}건, 전주 비교 문서는 1건입니다."
            in _pdf_text(original_pdf)
        )
        assert (
            len(original_revision["body"]["data"]["authored"]["weekly_summary"]) < 100
        )
        assert (
            original_revision["body"]["data"]["authored"]["document_analysis"]["order"]
            == expected_ids
        )
        ref = _call(
            request, "GET", f"/report-revisions/{prior_revision['id']}/outputs", 200
        )["items"][0]["file"]
        assert ref["sha256"] == prior_hash
        assert request("alice", "GET", f"/files/{ref['id']}").content == prior_pdf
        with runtime.engine.begin() as connection:
            frozen = UnitOfWork(connection).one(
                "approval_files", approval_id=approval_id, role="pdf"
            )
            assert frozen["frozen_sha256"] == prior_hash
    report_id, run_id, revision = _generate_report(
        request, runtime, template_id, records
    )
    body = revision["body"]
    facts = body["data"]["facts"]
    assert facts["document_count"]["value"] == len(expected_ids)
    assert facts["previous_document_count"]["value"] == 1
    assert facts["documents"]["order"] == expected_ids
    assert "sections" not in body
    edited = _edit_summary(request, report_id, revision, long=with_layout)
    assert edited["body"]["data"]["facts"] == facts
    assert edited["body"]["data"]["provenance"] == body["data"]["provenance"]
    pdf, expected_sha = _export(request, runtime, report_id, run_id, edited["id"])
    text = _pdf_text(pdf)
    assert "작성자가 수정한 실제 주간 요약" in text
    assert "다음 회의에서 원문의 해석을 확인합니다." in text
    assert "작성자가 기록한 해석" in text
    documents = facts["documents"]["rows"]
    if with_layout:
        assert all(identity not in text for identity in expected_ids)
        normalized_text = "".join(text.split())
        assert all(
            "".join(
                _format(documents[identity]["published"], calendar_date=True).split()
            )
            in normalized_text
            and "".join(_format(documents[identity]["company"]).split())
            in normalized_text
            for identity in expected_ids
        )
    else:
        # The fixture's unprofiled version keeps the existing generic renderer.
        assert all(identity in text for identity in expected_ids)
    assert hashlib.sha256(pdf).hexdigest() == expected_sha
    if with_layout:
        _assert_original_layout(original_pdf)
        assert text.count("연속 검토 000") == 1
        assert text.count("연속 검토 104") == 1
        assert text.count("추가 검토행 000") == 1
        assert text.count("추가 검토행 039") == 1
        assert "작성자가기록한해석12건재검토" in "".join(text.split())
        assert len(PdfReader(BytesIO(pdf)).pages) > 1
        _agenda_projection(runtime, edited["id"])
    changed = [row for row in json.loads(records) if row["doc_id"] != expected_ids[0]]
    _, _, changed_revision = _generate_report(
        request, runtime, template_id, json.dumps(changed, ensure_ascii=False).encode()
    )
    changed_facts = changed_revision["body"]["data"]["facts"]
    assert changed_facts["document_count"]["value"] == len(expected_ids) - 1
    assert changed_facts["previous_document_count"]["value"] == 1
    assert changed_facts["documents"]["order"] == expected_ids[1:]


def _generate_report(
    request,
    runtime,
    template_id,
    records,
    *,
    scope=SCOPE,
    period=PERIOD,
    role="investment_documents_dataset",
    filename="investment.json",
    media="application/json",
    completion_policy="private_finalize",
):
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
            "completion_policy": completion_policy,
            "scope_values": scope,
            **period,
        },
    )
    run_id = work["run"]["id"]
    item = _call(
        request,
        "POST",
        f"/runs/{run_id}/inputs",
        201,
        json={
            "source_kind": "direct",
            "client_filename": filename,
            **({"role_id": role} if role else {}),
        },
    )
    upload_id = _upload(
        request,
        {
            "purpose": "input",
            "run_id": run_id,
            "input_id": item["id"],
            "filename": filename,
            "media_type": media,
        },
        records,
    )
    _call(
        request,
        "POST",
        f"/inputs/{item['id']}/upload",
        202,
        json={"upload_id": upload_id},
    )
    _call(
        request,
        "POST",
        f"/runs/{run_id}/input-selection/complete",
        200,
        json={"input_modes": ["direct"]},
    )
    for kind in ("extract_document", "generate_report", "check_report"):
        with runtime.engine.begin() as conn:
            job_id = UnitOfWork(conn).one("jobs", kind=kind, run_id=run_id)["id"]
        assert execute(runtime, job_id), kind
    work_id = work["workflow"]["id"]
    report_id = _call(request, "GET", f"/workflows/{work_id}", 200)["latest_report_id"]
    revision = _call(request, "GET", f"/reports/{report_id}", 200)["current_revision"]
    return report_id, run_id, revision


def _edit_summary(request, report_id, revision, *, long=False):
    edit = _call(
        request,
        "POST",
        f"/reports/{report_id}/edits",
        201,
        json={
            "expected_revision_id": revision["id"],
            "observed_review_id": None,
            "observed_approval_id": None,
        },
    )
    draft_body = edit["draft"]["body"]
    draft_body["authored"]["weekly_summary"] = "작성자가 수정한 실제 주간 요약"
    if long:
        draft_body["authored"]["weekly_summary"] += "".join(
            f"\n연속 검토 {number:03d}" for number in range(105)
        )
    draft_body["authored"]["meeting_agenda"] = "다음 회의에서 원문의 해석을 확인합니다."
    rows = revision["body"]["data"]["facts"]["documents"]
    draft_body["authored"]["document_analysis"] = {
        "order": rows["order"],
        "rows": {
            key: {
                "theme": row["source_theme"]["value"],
                "judgment": "작성자가 기록한 해석 12건 재검토"
                if long
                else "작성자가 기록한 해석",
            }
            for key, row in rows["rows"].items()
        },
    }
    if long:
        _assert_fact_edit_rejected(request, edit, revision, draft_body, rows["order"])
        _append_authored_rows(draft_body, revision, rows["order"])
    draft = _call(
        request,
        "PUT",
        f"/edits/{edit['id']}/draft",
        200,
        json={
            "expected_revision_id": revision["id"],
            "expected_draft_version": edit["draft_version"],
            "draft": {
                "title": revision["title"],
                "body": draft_body,
                "delivery_config": revision["delivery_config"],
            },
        },
    )
    return _call(
        request,
        "POST",
        f"/edits/{edit['id']}/commit",
        201,
        json={
            "expected_revision_id": revision["id"],
            "expected_draft_version": draft["draft_version"],
        },
    )


def _pdf_text(data: bytes) -> str:
    return "\n".join(page.extract_text() for page in PdfReader(BytesIO(data)).pages)


def _assert_fact_edit_rejected(request, edit, revision, draft_body, row_ids):
    table = next(
        block
        for block in revision["document"]["blocks"]
        if block["id"] == "b_documents"
    )
    fact_roles = {
        cell["column_id"]
        for cell in table["cells"]
        if cell["role"] == "fact" and not cell["editable"]
    }
    assert fact_roles == {"doc_id", "published", "company"}
    fields = {block["id"]: block for block in revision["document"]["blocks"]}
    assert fields["b_document_count"]["content_role"] == "fact"
    assert fields["b_document_judgment"]["content_role"] == "authored"
    assert {cell["column_id"] for cell in table["cells"] if cell["editable"]} == {
        "theme",
        "judgment",
    }
    forged = deepcopy(draft_body)
    forged["authored"]["forged_fact"] = "잠긴 숫자 변경 99건"
    forged["layout_patch"]["tables"] = [
        {
            "table_id": "b_documents",
            "row_order": [*row_ids, "new-row"],
            "column_order": [column["id"] for column in table["columns"]],
            "added_row_ids": ["new-row"],
            "added_columns": [],
            "custom_cells": [
                {
                    "row_id": "new-row",
                    "column_id": "company",
                    "authored_field_id": "forged_fact",
                }
            ],
        }
    ]
    denied = request(
        "alice",
        "PUT",
        f"/edits/{edit['id']}/draft",
        json={
            "expected_revision_id": revision["id"],
            "expected_draft_version": edit["draft_version"],
            "draft": {
                "title": revision["title"],
                "body": forged,
                "delivery_config": revision["delivery_config"],
            },
        },
    )
    assert denied.status_code == 422, denied.text

    for row_order, column_order in (
        (row_ids[:-1], [column["id"] for column in table["columns"]]),
        (
            row_ids,
            [
                column["id"]
                for column in table["columns"]
                if column["id"] != "published"
            ],
        ),
    ):
        omitted = deepcopy(draft_body)
        omitted["layout_patch"]["tables"] = [
            {
                "table_id": "b_documents",
                "row_order": row_order,
                "column_order": column_order,
                "added_row_ids": [],
                "added_columns": [],
                "custom_cells": [],
            }
        ]
        denied = request(
            "alice",
            "PUT",
            f"/edits/{edit['id']}/draft",
            json={
                "expected_revision_id": revision["id"],
                "expected_draft_version": edit["draft_version"],
                "draft": {
                    "title": revision["title"],
                    "body": omitted,
                    "delivery_config": revision["delivery_config"],
                },
            },
        )
        assert denied.status_code == 422, denied.text


def _append_authored_rows(draft, revision, observed_rows):
    table = next(
        block
        for block in revision["document"]["blocks"]
        if block["id"] == "b_documents"
    )
    rows = [f"authored-{number:03d}" for number in range(40)]
    cells = []
    for number, row in enumerate(rows):
        authored_key = f"memo-{number:03d}"
        draft["authored"][authored_key] = f"추가 검토행 {number:03d}"
        cells.append(
            {"row_id": row, "column_id": "judgment", "authored_field_id": authored_key}
        )
    draft["layout_patch"]["tables"] = [
        {
            "table_id": "b_documents",
            "row_order": [*observed_rows, *rows],
            "column_order": [column["id"] for column in table["columns"]],
            "added_row_ids": rows,
            "added_columns": [],
            "custom_cells": cells,
        }
    ]


def _approve_prior_version(request, runtime, report_id, revision_id, reviewer_id):
    report_path = f"/reports/{report_id}"
    _call(
        request,
        "PUT",
        f"{report_path}/reviewer",
        200,
        json={"reviewer_id": reviewer_id, "expected_revision_id": revision_id},
    )
    path = f"/report-revisions/{revision_id}/outputs"
    job = _call(request, "POST", path, 202, json={"expected_revision_id": revision_id})
    assert execute(runtime, job["job_id"])
    [output] = _call(request, "GET", path, 200)["items"]
    review = _call(
        request,
        "POST",
        f"{report_path}/review-requests",
        201,
        json={"expected_revision_id": revision_id, "output_ids": [output["id"]]},
    )
    reviewed = request(
        "bob",
        "POST",
        f"/review-requests/{review['id']}/approve",
        json={
            "expected_revision_id": revision_id,
            "expected_config_digest": review["config_digest"],
        },
    )
    assert reviewed.status_code == 201, reviewed.text
    response = request("bob", "GET", f"/files/{output['file']['id']}")
    assert response.status_code == 200, response.text
    return response.content, output["file"]["sha256"], reviewed.json()["data"]["id"]


def _agenda_projection(runtime, revision_id):
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        revision = store.get("report_revisions", revision_id)
        definition = store.get("report_templates", revision["template_id"])["schema"]
    recipient = {"email": "recipient@example.test", "visible_section_ids": ["agenda"]}
    config = {**revision["delivery_config"], "recipients": [recipient]}
    snapshot = _flow_output_snapshot(
        {**revision, "delivery_config": config}, "alice", definition, "review"
    )
    [_, projection] = [item[1] for item in snapshot["projections"]]
    assert [block["id"] for block in projection["blocks"]] == ["b_meeting_agenda"]
    assert projection["blocks"][0]["content_role"] == "authored"
    assert projection["blocks"][0]["editable"] is False
    assert not projection["print_layout"]["tables"]
    assert all(
        "label" not in region
        for row in projection["print_layout"]["rows"]
        for region in row["regions"]
    )
    [key, _] = snapshot["projections"][1]
    data, _ = render_outputs(runtime, snapshot, [snapshot["projections"][1]])[key]
    text = _pdf_text(data)
    assert "다음 회의에서 원문의 해석을 확인합니다." in text
    assert (
        "WEEK IN REVIEW" not in text
        and "DOC_0001" not in text
        and "연속 검토" not in text
    )
    return data


def _assert_original_layout(data: bytes):
    with pdfplumber.open(BytesIO(data)) as pdf:
        assert len(pdf.pages) == 1
        page = pdf.pages[0]
        assert abs(page.width - 595.304) < 0.1 and abs(page.height - 841.89) < 0.1
        lines = page.extract_text_lines(return_chars=False)
        sidebar = next(line for line in lines if "WEEK IN REVIEW" in line["text"])
        assert 55 <= sidebar["x0"] <= 65
        summary = next(
            word
            for word in page.extract_words(use_text_flow=True)
            if word["text"] == "요약"
        )
        assert 190 <= summary["x0"] <= 240
        rectangle = next(
            rect
            for rect in page.rects
            if abs(rect["x0"] - 51) < 0.1 and 120 <= rect["width"] <= 123
        )
        assert abs(rectangle["height"] - 520.55) < 0.2
        assert tuple(
            round(value * 255) for value in rectangle["non_stroking_color"]
        ) == (238, 245, 242)
        text = page.extract_text()
        assert all(
            title in text
            for title in ("일자 / 기업", "주 테마·핵심 변수", "문서상 판단")
        )
        assert "문서 ID" not in text and "[주간 핵심 이슈]" not in text


def _export(request, runtime, report_id, run_id, revision_id):
    run = _call(request, "GET", f"/runs/{run_id}", 200)
    _call(
        request,
        "POST",
        f"/reports/{report_id}/finalize",
        201,
        json={
            "run_id": run_id,
            "expected_revision_id": revision_id,
            "expected_state_version": run["state_version"],
        },
    )
    path = f"/report-revisions/{revision_id}/outputs"
    job = _call(
        request,
        "POST",
        path,
        202,
        json={
            "expected_revision_id": revision_id,
            "purpose": "personal_export",
        },
    )
    assert execute(runtime, job["job_id"])
    ref = _call(request, "GET", path, 200)["items"][0]["file"]
    result = request("alice", "GET", f"/files/{ref['id']}")
    assert result.status_code == 200
    return result.content, ref["sha256"]


def test_D04_03_company_context_binds_original_masthead_in_worker_pdf(
    company_case, tmp_path, monkeypatch
):
    request, _, runtime = company_case
    definition = json.loads((FIXTURES / "D04-03-definition.json").read_text())
    original = (FIXTURES / "blank-weekly.pdf").read_bytes()
    _fixture_layout_registry(monkeypatch, tmp_path, "D04-03", original)
    catalog = {
        "templates": [
            {
                "template_key": "D04-03",
                "catalog_visibility": "template_only",
                "pdf_sha256": hashlib.sha256(original).hexdigest(),
            }
        ]
    }

    records = [
        {
            "doc_id": "DOC_0001",
            "publish_time": "2025-02-12T09:00:00+09:00",
            "title": "계산 검증 원자료",
            "raw_text": "투자 판단 측면에서는 '중립' 의견이 제시된다.",
            "summary_text": "선택된 원자료 요약",
            "pdf_filename": "DOC_0001_삼성전자_반도체.pdf",
        }
    ]
    selected = tmp_path / "selected.json"
    selected.write_text(json.dumps(records, ensure_ascii=False))
    empty = tmp_path / "empty.json"
    empty.write_text("[]")
    cases = tmp_path / "cases.json"
    cases.write_text(
        json.dumps(
            [
                {
                    "id": "selected",
                    "scope_values": {
                        "report_date": "2025-02-20",
                        "company": "삼성전자",
                    },
                    "period_start": "2025-01-01T00:00:00+09:00",
                    "period_end": "2025-02-20T08:00:00+09:00",
                    "source": selected.name,
                    "expected": {
                        "document_count": 1,
                        "judgment_change_count": 0,
                        "document_ids": ["DOC_0001"],
                    },
                },
                {
                    "id": "empty",
                    "scope_values": {
                        "report_date": "2025-02-20",
                        "company": "삼성전자",
                    },
                    "period_start": "2025-01-01T00:00:00+09:00",
                    "period_end": "2025-02-20T08:00:00+09:00",
                    "source": empty.name,
                    "expected": {
                        "document_count": 0,
                        "judgment_change_count": None,
                        "document_ids": [],
                    },
                },
            ],
            ensure_ascii=False,
            indent=2,
        )
    )

    registered = register_verified(
        runtime,
        definition,
        original,
        catalog,
        cases,
        version=99,
        reference_layout=True,
    )
    report_id, run_id, revision = _generate_report(
        request,
        runtime,
        registered["id"],
        json.dumps(records, ensure_ascii=False).encode(),
        scope={"report_date": "2025-02-20", "company": "삼성전자"},
        period={
            "period_start": "2025-01-01T00:00:00+09:00",
            "period_end": "2025-02-20T08:00:00+09:00",
        },
    )

    context = "삼성전자 | 반도체"
    assert revision["body"]["data"]["facts"]["company_context"]["value"] == context
    company_block = next(
        block
        for block in revision["document"]["blocks"]
        if block["id"] == "company_context"
    )
    assert company_block["text"] == context
    pdf, _ = _export(request, runtime, report_id, run_id, revision["id"])
    assert context in _pdf_text(pdf)


def test_D11_02_반복_내_사실표의_원본행_삭제를_API에서_거절한다(company_case):
    request, users, runtime = company_case
    definition, body = _d11_repeat_case()
    with runtime.engine.begin() as connection:
        template = UnitOfWork(connection).add(
            "report_templates",
            template_key="D11-02",
            version=1,
            schema=definition,
            enabled=True,
            owner_id=None,
            owner_company_id=None,
        )
    started = _call(
        request,
        "POST",
        "/workflows",
        201,
        json={
            "template_id": template["id"],
            "input_modes": ["direct"],
            "source_ids": [],
            "work_context": {"kind": "personal"},
            "completion_policy": "independent_review",
            "scope_values": {},
        },
    )
    run_id = started["run"]["id"]
    workflow_id = started["workflow"]["id"]
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        store.change("workflow_runs", {"id": run_id}, status="editing")
        report = store.add(
            "reports",
            owner_id=users["alice"],
            workflow_id=workflow_id,
            known_max_version=1,
            state_version=1,
        )
        revision = store.add(
            "report_revisions",
            owner_id=users["alice"],
            workflow_id=workflow_id,
            run_id=run_id,
            report_id=report["id"],
            version_no=1,
            title="D11-02 반복 사실표 잠금 시험",
            body=body,
            template_id=template["id"],
            source_refs=[],
            delivery_config={
                "recipients": [],
                "attachment_ref_ids": [],
                "output_source_ids": [],
                "output_format": "pdf",
            },
            created_by=users["alice"],
        )
        store.change("reports", {"id": report["id"]}, latest_revision_id=revision["id"])

    edit = _call(
        request,
        "POST",
        f"/reports/{report['id']}/edits",
        201,
        json={
            "expected_revision_id": revision["id"],
            "observed_review_id": None,
            "observed_approval_id": None,
        },
    )
    repeated = next(
        block
        for block in edit["document"]["blocks"]
        if block["id"] == "investigation_details"
    )
    child_table_id = repeat_table_instance_id(
        "investigation_details", "investigation_services", "2026-02-01"
    )
    child_table = next(
        block
        for block in repeated["repeat_items"][0]["blocks"]
        if block["id"] == child_table_id
    )
    assert child_table["row_ids"] == ["service-row-1"]

    draft_body = edit["draft"]["body"]
    draft_body["layout_patch"]["tables"] = [
        {
            "table_id": child_table_id,
            "row_order": [],
            "column_order": [column["id"] for column in child_table["columns"]],
            "added_row_ids": [],
            "added_columns": [],
            "custom_cells": [],
        }
    ]
    denied = request(
        "alice",
        "PUT",
        f"/edits/{edit['id']}/draft",
        json={
            "expected_revision_id": revision["id"],
            "expected_draft_version": edit["draft_version"],
            "draft": {
                "title": revision["title"],
                "body": draft_body,
                "delivery_config": revision["delivery_config"],
            },
        },
    )
    assert denied.status_code == 422, denied.text


def _d11_repeat_case():
    table_ids = (
        "investigation_services",
        "investigation_display_skus",
        "investigation_display_resources",
    )
    fact_cell = {
        "type": "object",
        "properties": {
            "value": {"type": ["string", "null"]},
            "unit": {"type": "string"},
            "status": {"const": "available"},
            "verification": {"const": "scenario"},
            "evidence_ids": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["value", "unit", "status", "verification", "evidence_ids"],
        "additionalProperties": False,
    }
    row_set = {
        "type": "object",
        "properties": {
            "order": {"type": "array", "items": {"type": "string"}},
            "rows": {
                "type": "object",
                "additionalProperties": {
                    "type": "object",
                    "additionalProperties": fact_cell,
                },
            },
        },
        "required": ["order", "rows"],
        "additionalProperties": False,
    }
    investigations = {
        "order": ["2026-02-01"],
        "rows": {
            "2026-02-01": {
                "candidate_date": _scenario_fact("2026-02-01"),
                "heading": _scenario_fact("2026-02-01 일별 검토"),
            }
        },
    }
    child_rows = {
        table_id: {
            "order": ["service-row-1"],
            "rows": {
                "service-row-1": {
                    "candidate_date": _scenario_fact("2026-02-01"),
                    "service": _scenario_fact("Compute"),
                    "delta": _scenario_fact("700"),
                }
            },
        }
        for table_id in table_ids
    }
    child_tables = [
        {
            "id": table_id,
            "kind": "child_table",
            "title": table_id,
            "row_source": {"origin": "facts", "field_id": table_id},
            "parent_field_id": "candidate_date",
            "columns": [
                {
                    "id": column_id,
                    "title": column_id,
                    "binding": {"kind": "row", "field_id": column_id},
                    "role": "fact",
                    "style": {},
                }
                for column_id in ("service", "delta")
            ],
        }
        for table_id in table_ids
    ]
    definition = {
        "definition_format": "flow_v2",
        "catalog_visibility": "official",
        "template_key": "D11-02",
        "title": "D11-02 반복 표 잠금 시험",
        "fields": [],
        "facts_schema": {
            "type": "object",
            "properties": {
                "investigations": row_set,
                **{table_id: row_set for table_id in table_ids},
            },
            "required": ["investigations", *table_ids],
            "additionalProperties": False,
        },
        "authored_schema": {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        },
        "scope_schema": {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        },
        "calculation_plan": {"mode": "none"},
        "document_spec": {
            "page": {
                "size": "A4",
                "orientation": "portrait",
                "margin_pt": 42,
                "header": "D11-02",
                "footer": "D11-02",
                "page_numbers": True,
            },
            "groups": [{"id": "details", "title": "조사 상세"}],
            "blocks": [
                {
                    "id": "investigation_details",
                    "kind": "repeat",
                    "title": "관찰일별 상세 조사",
                    "visibility_group": "details",
                    "required_display": True,
                    "style": {},
                    "row_source": {"origin": "facts", "field_id": "investigations"},
                    "item_blocks": [
                        {"id": "heading", "kind": "field", "field_id": "heading"},
                        *child_tables,
                    ],
                }
            ],
            "default_style": {},
        },
    }
    body = {
        "body_format": "template_data_v2",
        "data": {
            "facts": {"investigations": investigations, **child_rows},
            "authored": {},
            "provenance": {"sample": {"kind": "sample", "label": "검증 데이터"}},
            "authored_evidence": {},
        },
        "layout_patch": {
            "block_order": [],
            "hidden_block_ids": [],
            "tables": [],
            "styles": [],
        },
        "followups": [],
    }
    return definition, body


def _scenario_fact(value: str) -> dict:
    return {
        "value": value,
        "unit": "none",
        "status": "available",
        "verification": "scenario",
        "evidence_ids": ["sample"],
    }
