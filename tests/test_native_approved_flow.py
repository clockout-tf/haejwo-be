"""Exercise each approved native version through the product API and PDF worker."""

import hashlib
import json
import sys
from datetime import UTC, datetime
from io import BytesIO
from os import environ
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from pypdf import PdfReader

from app.core.exceptions import AppError
from app.modules.report.flow_generation import generated_body, writer_contract
from app.modules.report.native_flow import document_facts
from app.platform.database.store import UnitOfWork
from app.use_cases.native_definition import convert
from app.use_cases.native_flow_templates import register_native_flow
from app.workers.engine import execute
from scripts.register_template import main
from tests.test_approved_report_templates import (
    TEMPLATE_DIRECTORY,
    TEMPLATE_SOURCES,
    TEMPLATE_VERSIONS,
)
from tests.test_poc_company import company_case
from tests.test_poc_flow_recipient_projection import _recipient
from tests.test_poc_registered_calculation import _call
from tests.test_public_flow_template import _export, _generate_report

__all__ = ["company_case"]

CASES = {
    "weekly_report": ("previous_week_tasks", "진행 상황", "차주 계획"),
    "periodic_report": ("major_work_results", "완료 업무 및 성과", "전기 대비 변화"),
    "meeting_minutes": ("discussion", "참석자 의견", "후속 조치사항"),
    "expense_approval": ("expense_items", "합계금액", "증빙자료 첨부"),
}
EXPENSE_ROLE = "native_expense_receipts"


def _cli(monkeypatch, capsys, runtime, key, *options):
    for name, value in {
        "DATABASE_URL": runtime.config.database_url,
        "APP_ENV": "test",
        "USE_TEST_ADAPTERS": "true",
        "DOCUMENT_INDEX_BACKEND": "memory",
        "STORAGE_DIR": runtime.config.storage_dir,
        "PDF_FONT_REGULAR": runtime.config.pdf_font_regular,
        "PDF_FONT_BOLD": runtime.config.pdf_font_bold,
    }.items():
        monkeypatch.setenv(name, str(value))
    stem = TEMPLATE_SOURCES[key]
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "register_template",
            str(TEMPLATE_DIRECTORY / "definitions" / f"{key}.json"),
            "--apply-approved",
            "--markdown",
            str(TEMPLATE_DIRECTORY / f"{stem}.md"),
            "--docx",
            str(TEMPLATE_DIRECTORY / f"{stem}.docx"),
            *options,
        ],
    )
    main()
    return json.loads(capsys.readouterr().out)


def _source(key, marker, second):
    if key != "expense_approval":
        rows = [marker]
        if second:
            rows.extend(f"가상 변경 세부 {index}번" for index in range(2, 6))
        return (
            "\n".join(f"결과: {row}" for row in rows).encode(),
            {"role": None, "filename": "native.txt", "media": "text/plain"},
        )
    receipts = [
        {
            "receipt_id": "receipt_1",
            "expense_date": "2025-02-04",
            "vendor": marker,
            "item": "교육비",
            "account": "교육훈련비",
            "description": marker,
            "supply_krw": 12500 if second else 10000,
            "vat_krw": 1300 if second else 600,
            "total_krw": 999999,
        },
        {
            "receipt_id": "receipt_2",
            "expense_date": "2025-02-05",
            "vendor": "가상 비과세 거래처",
            "item": "운영비",
            "account": "운영비",
            "description": "면세 증빙",
            "supply_krw": 4000,
            "vat_krw": 0,
            "total_krw": 999999,
        },
    ]
    if second:
        headers = list(receipts[0])
        rows = [
            ",".join(str(receipt[column]) for column in headers) for receipt in receipts
        ]
        return (
            "\n".join([",".join(headers), *rows]).encode(),
            {"role": EXPENSE_ROLE, "filename": "expense.csv", "media": "text/csv"},
        )
    return (
        json.dumps(receipts, ensure_ascii=False).encode(),
        {"role": EXPENSE_ROLE, "filename": "expense.json", "media": "application/json"},
    )


def _case_writer(table_id):
    """Local provider fixture returns excerpts of each real uploaded source."""

    def generate(sources, template, **_):
        fields = template["authored_schema"]["properties"]
        assert {"author_note", "department", "approval_record"}.isdisjoint(fields)
        if table_id == "expense_items":
            note = template["facts"]["expense_items"]["rows"]["receipt_1"][
                "description"
            ]["value"]
            values = {"expense_title": note, "purpose": "가상 교육 행사 정산"}
        else:
            markers = [
                line.removeprefix("결과: ").strip()
                for source in sources
                for line in source["text"].splitlines()
                if line.startswith("결과: ")
            ]
            properties = fields[table_id]["properties"]["rows"]["additionalProperties"][
                "properties"
            ]
            rows = {
                f"case_{number}": dict.fromkeys(properties, marker)
                for number, marker in enumerate(markers, 1)
            }
            values = {
                table_id: {
                    "order": list(rows),
                    "rows": rows,
                }
            }
            if "overview" in fields:
                values["overview"] = markers[0]
        return {
            "values": [
                {
                    "field_id": field,
                    "value_json": json.dumps(value, ensure_ascii=False),
                    "evidence_keys": list(template["evidence"])[:1],
                }
                for field, value in values.items()
            ]
        }

    return generate


def _approved_original(key):
    stem = TEMPLATE_SOURCES[key]
    return (
        json.loads((TEMPLATE_DIRECTORY / "definitions" / f"{key}.json").read_bytes()),
        (TEMPLATE_DIRECTORY / f"{stem}.md").read_bytes(),
        (TEMPLATE_DIRECTORY / f"{stem}.docx").read_bytes(),
    )


def _edit(request, report_id, revision, field=None, text=None, *, recipient=None):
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
    draft = edit["draft"]
    if recipient:
        draft["delivery_config"]["recipients"] = [recipient]
    else:
        draft["body"]["authored"][field] = text
    if field == "purpose":
        forged = {
            **draft,
            "body": {**draft["body"], "facts": {"expense_items": 999999}},
        }
        failed = request(
            "alice",
            "PUT",
            f"/edits/{edit['id']}/draft",
            json={
                "expected_revision_id": revision["id"],
                "expected_draft_version": edit["draft_version"],
                "draft": forged,
            },
        )
        assert failed.status_code == 422
        protected_columns = [
            "expense_date",
            "vendor",
            "item",
            "account",
            "description",
            "supply_krw",
            "vat_krw",
            "total_krw",
        ]
        rows = ["receipt_1", "receipt_2", "total"]
        layout = draft["body"]["layout_patch"]
        wrong_column = {
            "table_id": "expense_items",
            "row_order": [*rows, "receipt_forged"],
            "column_order": protected_columns,
            "added_row_ids": ["receipt_forged"],
            "added_columns": [],
            "custom_cells": [
                {
                    "row_id": "receipt_forged",
                    "column_id": "total_krw",
                    "authored_field_id": "cell:fake_total",
                }
            ],
        }
        forged = {
            **draft,
            "body": {
                **draft["body"],
                "layout_patch": {**layout, "tables": [wrong_column]},
                "authored": {**draft["body"]["authored"], "cell:fake_total": "999999"},
            },
        }
        rejected = request(
            "alice",
            "PUT",
            f"/edits/{edit['id']}/draft",
            json={
                "expected_revision_id": revision["id"],
                "expected_draft_version": edit["draft_version"],
                "draft": forged,
            },
        )
        assert rejected.status_code == 422, rejected.text
        layout["tables"] = [
            {
                "table_id": "expense_items",
                "row_order": rows,
                "column_order": [*protected_columns, "extra_note"],
                "added_row_ids": [],
                "added_columns": [{"id": "extra_note", "title": "확인 메모"}],
                "custom_cells": [
                    {
                        "row_id": "receipt_1",
                        "column_id": "extra_note",
                        "authored_field_id": "cell:expense_note",
                    }
                ],
            }
        ]
        draft["body"]["authored"]["cell:expense_note"] = "가상 메모"
    saved = _call(
        request,
        "PUT",
        f"/edits/{edit['id']}/draft",
        200,
        json={
            "expected_revision_id": revision["id"],
            "expected_draft_version": edit["draft_version"],
            "draft": draft,
        },
    )
    return _call(
        request,
        "POST",
        f"/edits/{edit['id']}/commit",
        201,
        json={
            "expected_revision_id": revision["id"],
            "expected_draft_version": saved["draft_version"],
        },
    )


@pytest.mark.parametrize("key", CASES)
def test_승인된_기존_양식을_새_버전으로_등록하고_보고서와_PDF를_생성한다(
    company_case, monkeypatch, capsys, key
):
    request, _, runtime = company_case
    old = _cli(monkeypatch, capsys, runtime, key)
    new = _cli(monkeypatch, capsys, runtime, key, "--native-flow")
    assert new["version"] == TEMPLATE_VERSIONS[key] + 1
    assert old["id"] != new["id"]
    assert _cli(monkeypatch, capsys, runtime, key, "--native-flow") == new
    assert (
        _call(request, "GET", f"/templates/{old['id']}", 200)["version"]
        == old["version"]
    )
    assert (
        _call(request, "GET", f"/templates/{new['id']}", 200)["definition_format"]
        == "flow_v2"
    )
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        assert store.get("report_templates", old["id"])["enabled"]
        docx_digest = hashlib.sha256(
            (TEMPLATE_DIRECTORY / f"{TEMPLATE_SOURCES[key]}.docx").read_bytes()
        ).hexdigest()
        assert (
            store.one(
                "report_template_assets", template_id=new["id"], asset_role="source"
            )["sha256"]
            == docx_digest
        )
        assert (
            store.one(
                "report_template_assets", template_id=old["id"], asset_role="docx"
            )["sha256"]
            == docx_digest
        )
    table_id, expected_header, expected_section = CASES[key]
    monkeypatch.setattr(runtime.adapters, "generate", _case_writer(table_id))
    evidence = []
    for index, marker in enumerate(("가상 일차 원자료", "가상 변경 원자료")):
        raw, upload = _source(key, marker, index == 1)
        report, run, revision = _generate_report(
            request, runtime, new["id"], raw, scope={}, **upload
        )
        assert revision["body"]["body_format"] == "template_data_v2"
        assert revision["template_id"] == new["id"]
        data = revision["body"]["data"]
        assert data["facts"]["author"]["value"] == "alice"
        amounts = None
        if key == "expense_approval":
            items = data["facts"]["expense_items"]
            assert items["order"] == ["receipt_1", "receipt_2", "total"]
            amounts = [
                [
                    items["rows"][row][column]["value"]
                    for column in ("supply_krw", "vat_krw", "total_krw")
                ]
                for row in items["order"]
            ]
            assert amounts == (
                [[12500, 1300, 13800], [4000, 0, 4000], [16500, 1300, 17800]]
                if index
                else [[10000, 600, 10600], [4000, 0, 4000], [14000, 600, 14600]]
            )
        else:
            rows = data["authored"][table_id]["rows"]
            assert len(rows) == (5 if index else 1)
            assert marker in rows["case_1"].values()
        assert "approval_record" not in data["authored"]
        if key == "weekly_report":
            assert data["authored"]["author_note"] == ""
        edit_field = {
            "weekly_report": "author_note",
            "periodic_report": "overview",
            "meeting_minutes": "meeting_name",
            "expense_approval": "purpose",
        }[key]
        edited_text = f"가상 직접 편집 {index + 1}"
        edit = _edit(request, report, revision, edit_field, edited_text)
        pdf, digest = _export(request, runtime, report, run, edit["id"])
        parsed = PdfReader(BytesIO(pdf))
        pdf_text = "\n".join(page.extract_text() for page in parsed.pages)
        assert hashlib.sha256(pdf).hexdigest() == digest
        assert all(
            label in pdf_text
            for label in (
                edited_text,
                marker,
                expected_header,
                expected_section,
                "결재·검토란",
                "alice",
            )
        )
        assert "999999" not in pdf_text
        if index and not amounts:
            assert "가상 변경 세부 5번" in pdf_text
        if amounts:
            assert all(str(value) in pdf_text for row in amounts for value in row)
            assert "가상 메모" in pdf_text
        evidence.append(
            {
                "input_sha256": hashlib.sha256(raw).hexdigest(),
                "pdf_sha256": digest,
                "pages": len(parsed.pages),
                "extracted_pdf_text": pdf_text,
                "expense_amounts_krw": amounts,
            }
        )
        if target := environ.get("HAEJWO_POC_NATIVE_EVIDENCE"):
            path = Path(target)
            path.mkdir(parents=True, exist_ok=True)
            (path / f"{key}-{index + 1}.pdf").write_bytes(pdf)
    if target := environ.get("HAEJWO_POC_NATIVE_EVIDENCE"):
        (Path(target) / f"{key}.json").write_text(
            json.dumps(
                {
                    "template_key": key,
                    "original_version": old["version"],
                    "flow_version": new["version"],
                    "original_docx_sha256": docx_digest,
                    "cases": evidence,
                },
                ensure_ascii=False,
                indent=2,
            )
        )


def test_작성구역_위조를_보낸_모델_응답은_저장하지_않는다():
    definition = convert(*_approved_original("weekly_report"))
    marks = document_facts(
        definition,
        actor_name="가상 작성자",
        created_at=datetime(2025, 2, 5, 12, tzinfo=UTC),
        report_start=datetime(2025, 2, 3, tzinfo=UTC),
        report_end=datetime(2025, 2, 10, tzinfo=UTC),
        zone=ZoneInfo("Asia/Seoul"),
    )
    for field in ("author_note", "department", "approval_record"):
        assert (
            field
            not in writer_contract(definition, [])["authored_schema"]["properties"]
        )
        with pytest.raises(AppError) as error:
            generated_body(
                definition,
                [],
                {
                    "values": [
                        {
                            "field_id": field,
                            "value_json": '"가상 위조"',
                            "evidence_keys": [],
                        }
                    ]
                },
                facts=marks.facts,
                provenance=marks.provenance,
            )
        assert error.value.info["code"] == "INVALID_CONTENT"


def test_원본이_다른_MD와_테스트_어댑터_비활성화에서는_새_양식을_등록하지_않는다(
    company_case, monkeypatch, capsys
):
    _, _, runtime = company_case
    key = "weekly_report"
    old = _cli(monkeypatch, capsys, runtime, key)
    definition, markdown, docx = _approved_original(key)
    with pytest.raises(AppError) as mismatch:
        register_native_flow(runtime, definition, markdown + b"\nOther text\n", docx)
    assert mismatch.value.info["code"] == "IDEMPOTENCY_CONFLICT"
    monkeypatch.setattr(runtime.config, "use_test_adapters", False)
    with pytest.raises(AppError) as disabled:
        register_native_flow(runtime, definition, markdown, docx)
    assert disabled.value.info["code"] == "INVALID_STATE"
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        [only] = store.rows("report_templates", template_key=key)
        assert only["id"] == old["id"] and only["enabled"]


def test_흐름_버전을_등록한_뒤에도_구형_승인_PDF와_승인_해시가_같다(
    company_case, monkeypatch, capsys
):
    request, users, runtime = company_case
    key = "weekly_report"
    legacy = _cli(monkeypatch, capsys, runtime, key)
    report, _, revision = _generate_report(
        request,
        runtime,
        legacy["id"],
        "가상 기존 보고 자료".encode(),
        scope={},
        role=None,
        filename="legacy.txt",
        media="text/plain",
        completion_policy="independent_review",
    )
    assert "body_format" not in revision["body"]
    revision = _edit(
        request,
        report,
        revision,
        recipient=_recipient("bob@example.test", "current_week_tasks"),
    )
    report_path = f"/reports/{report}"
    revision_id = revision["id"]
    outputs_path = f"/report-revisions/{revision_id}/outputs"
    _call(
        request,
        "PUT",
        report_path + "/reviewer",
        200,
        json={"reviewer_id": users["bob"], "expected_revision_id": revision_id},
    )
    queued = _call(
        request,
        "POST",
        outputs_path,
        202,
        json={"expected_revision_id": revision_id},
    )
    assert execute(runtime, queued["job_id"])
    outputs = _call(request, "GET", outputs_path, 200)["items"]
    [output] = [row for row in outputs if row["audience_key"] == "full"]
    review = _call(
        request,
        "POST",
        report_path + "/review-requests",
        201,
        json={
            "expected_revision_id": revision_id,
            "output_ids": [row["id"] for row in outputs],
        },
    )
    approved = request(
        "bob",
        "POST",
        f"/review-requests/{review['id']}/approve",
        json={
            "expected_revision_id": revision_id,
            "expected_config_digest": review["config_digest"],
        },
    )
    assert approved.status_code == 201, approved.text
    approval_id = approved.json()["data"]["id"]
    file_path = f"/files/{output['file']['id']}"
    original = request("bob", "GET", file_path)
    assert original.status_code == 200 and original.content.startswith(b"%PDF-")
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        before = store.get("approvals", approval_id)
        frozen = store.one(
            "approval_files", approval_id=approval_id, role="pdf", audience_key="full"
        )
    assert hashlib.sha256(original.content).hexdigest() == frozen["frozen_sha256"]

    registered = _cli(monkeypatch, capsys, runtime, key, "--native-flow")
    assert registered["id"] != legacy["id"]
    assert request("bob", "GET", file_path).content == original.content
    assert request("charlie", "GET", file_path).status_code == 404
    current = _call(request, "GET", report_path, 200)["current_revision"]
    assert current["id"] == revision_id and current["body"] == revision["body"]
    assert current["template_id"] == legacy["id"]
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        assert store.get("approvals", approval_id) == before
        assert (
            store.one(
                "approval_files",
                approval_id=approval_id,
                role="pdf",
                audience_key="full",
            )
            == frozen
        )

    authored = "가상 기본 시험 어댑터로 생성"
    report, run, new = _generate_report(
        request,
        runtime,
        registered["id"],
        authored.encode(),
        scope={},
        role=None,
        filename="current.txt",
        media="text/plain",
    )
    assert authored in new["body"]["data"]["authored"].values()
    native_pdf, native_digest = _export(request, runtime, report, run, new["id"])
    assert authored in PdfReader(BytesIO(native_pdf)).pages[0].extract_text()
    assert hashlib.sha256(native_pdf).hexdigest() == native_digest
    if target := environ.get("HAEJWO_POC_NATIVE_EVIDENCE"):
        path = Path(target)
        path.mkdir(parents=True, exist_ok=True)
        (path / "weekly_report-legacy-approved.pdf").write_bytes(original.content)
        (path / "weekly_report-default-adapter.pdf").write_bytes(native_pdf)
        (path / "weekly_report-legacy-approved.json").write_text(
            json.dumps(
                {
                    "template_key": key,
                    "original_version": legacy["version"],
                    "flow_version": registered["version"],
                    "approval_snapshot_sha256": before["snapshot_sha256"],
                    "approved_pdf_sha256": frozen["frozen_sha256"],
                    "same_bytes_after_registration": True,
                    "same_legacy_revision_after_registration": True,
                    "unassigned_viewer_status": 404,
                    "native_default_adapter_pdf_sha256": native_digest,
                },
                indent=2,
            )
        )
