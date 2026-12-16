import json
from io import BytesIO
from types import SimpleNamespace

import pytest
from docx import Document
from pypdf import PdfReader

from app.core.exceptions import AppError
from app.modules.report import require_confirmed_template_fields
from app.modules.report.docx_output import fill_docx
from app.modules.report.renderer import PdfRenderer
from app.modules.report.service import (
    backup_snapshot,
    prepare_job,
    project_output,
    render_outputs,
    save_draft,
)
from app.modules.report.template_body import formal_template_body
from app.modules.review import request_review
from app.modules.settings.template_assets import TemplateAsset
from app.modules.settings.templates import register_template
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork, create_engine
from app.platform.docx_output import open_docx, parse_mapping
from app.platform.storage.files import LocalStorage, sha
from app.use_cases.report_flow import start_edit
from app.use_cases.review_flow import approve
from tests.fixtures.pdf_fonts import pdf_font_paths


def _definition():
    return {
        "title": "업무 양식",
        "sections": ["summary", "items"],
        "x-docx-mapping": {
            "fields": [
                {
                    "source": "section",
                    "section_id": "summary",
                    "table": 1,
                    "row": 1,
                    "column": 2,
                }
            ],
            "repeats": [
                {
                    "section_id": "items",
                    "table": 2,
                    "first_row": 2,
                    "last_row": 3,
                    "headers": ["항목", "결과"],
                }
            ],
        },
    }


def _docx():
    document = Document()
    document.add_paragraph("승인된 원본 양식 제목", style="Title")
    document.add_table(rows=1, cols=2).cell(0, 0).text = "원본 요약 칸"
    table = document.add_table(rows=4, cols=2)
    table.cell(0, 0).text = "항목"
    table.cell(0, 1).text = "결과"
    table.cell(3, 0).merge(table.cell(3, 1)).text = "정적 하단 행"
    output = BytesIO()
    document.save(output)
    return output.getvalue()


def _register(unit_of_work, storage, definition):
    return register_template(
        unit_of_work,
        "mapped_report",
        1,
        definition,
        markdown_data="# 작성 기준".encode(),
        docx_data=_docx(),
        storage=storage,
    )


def test_등록된_양식_버전은_Docx_매핑_변경을_거부한다(postgres_database_url, tmp_path):
    definition = _definition()
    public_schema = {key: definition[key] for key in ("title", "sections")}
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    storage = LocalStorage(tmp_path)
    try:
        with engine.begin() as connection:
            unit_of_work = UnitOfWork(connection)
            original = unit_of_work.add(
                "report_templates",
                template_key="mapped_report",
                version=1,
                schema=public_schema,
                enabled=True,
            )
            with pytest.raises(AppError) as conflict:
                _register(unit_of_work, storage, definition)
            assert conflict.value.info["code"] == "IDEMPOTENCY_CONFLICT"
            assert unit_of_work.get("report_templates", original["id"])["schema"] == (
                public_schema
            )
            assert (
                unit_of_work.rows("report_template_assets", template_id=original["id"])
                == []
            )
            assert (
                storage.read_if_exists(
                    "system/templates/mapped_report/v1/template.docx"
                )
                is None
            )
    finally:
        engine.dispose()


def test_실제_머리글과_다른_정의는_원본_저장_전에_거부한다(
    postgres_database_url, tmp_path
):
    definition = _definition()
    definition["x-docx-mapping"]["repeats"][0]["headers"] = ["뒤바뀜", "결과"]
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    storage = LocalStorage(tmp_path)
    try:
        with engine.begin() as connection:
            unit_of_work = UnitOfWork(connection)
            with pytest.raises(AppError) as error:
                _register(unit_of_work, storage, definition)
            assert error.value.info["code"] == "VALIDATION_ERROR"
            assert (
                unit_of_work.one("report_templates", template_key="mapped_report")
                is None
            )
            assert (
                storage.read_if_exists(
                    "system/templates/mapped_report/v1/template.docx"
                )
                is None
            )
    finally:
        engine.dispose()


def test_실제_docx_순서로_반복행과_수신자별_pdf를_출력한다(tmp_path):
    sections = [
        {"id": "summary", "order": 1, "title": "요약", "text": "수신자 비공개 요약"},
        {
            "id": "items",
            "order": 2,
            "title": "일감",
            "text": "",
            "tables": [
                {
                    "headers": ["항목", "결과"],
                    "rows": [
                        ["첫 번째 일감", "완료"],
                        ["두 번째 일감", "진행"],
                        ["세 번째 일감", "대기"],
                    ],
                }
            ],
        },
    ]
    body = {"sections": sections, "followups": []}
    projections = [
        ("full", project_output(None, body)),
        ("recipient", project_output(None, body, {"visible_section_ids": ["items"]})),
    ]
    storage = LocalStorage(tmp_path)
    renderer = PdfRenderer(*pdf_font_paths())

    originals = {"markdown": "# 검증".encode(), "docx": _docx()}
    assets = []
    for role, original in originals.items():
        storage.put(role, original)
        assets.append(TemplateAsset(role, role, sha(original), len(original)))
    snapshot = {
        "title": "테스트 보고서",
        "author": "김 작성자",
        "template_assets": tuple(assets),
        "docx_mapping": _definition()["x-docx-mapping"],
        "template_section_ids": {"summary", "items"},
        "template_values": {"author": "김 작성자"},
    }
    output = render_outputs(
        SimpleNamespace(storage=storage, renderer=renderer), snapshot, projections
    )
    text = {
        key: "\n".join(page.extract_text() for page in PdfReader(BytesIO(pdf)).pages)
        for key, (pdf, _) in output.items()
    }
    assert "승인된 원본 양식 제목" in text["full"]
    assert "수신자 비공개 요약" in text["full"]
    assert "수신자 비공개 요약" not in text["recipient"]
    for contents in text.values():
        words = [
            "원본 요약 칸",
            "항목",
            "첫 번째 일감",
            "두 번째 일감",
            "세 번째 일감",
            "정적 하단 행",
        ]
        assert [contents.index(word) for word in words] == sorted(
            contents.index(word) for word in words
        )
        assert contents.count("세 번째 일감") == 1


def test_회의록_후속조치에는_수신자에게_허용된_확정값만_들어간다():
    definition = _definition()
    definition["sections"] = ["summary"]
    definition["x-docx-mapping"]["repeats"] = [
        {
            "from_followups": True,
            "table": 2,
            "first_row": 2,
            "last_row": 3,
            "headers": ["후속 조치", "담당자", "기한"],
        }
    ]
    document = Document()
    document.add_table(rows=1, cols=2)
    table = document.add_table(rows=3, cols=3)
    for cell, label in zip(
        table.rows[0].cells, ("후속 조치", "담당자", "기한"), strict=True
    ):
        cell.text = label
    output = BytesIO()
    document.save(output)
    mapped = open_docx(output.getvalue())
    mapping = parse_mapping(mapped, definition["x-docx-mapping"], {"summary"})
    remaining = fill_docx(
        mapped,
        mapping,
        {
            "sections": [],
            "followups": [
                {
                    "description": "확인 요청",
                    "deadline_at": "2026-12-08",
                    "locations": [],
                }
            ],
        },
        {},
    )
    pdf = PdfRenderer(*pdf_font_paths()).render(
        "회의록", remaining, "김 작성자", template_document=mapped
    )
    assert [cell.text for cell in mapped.tables[1].rows[1].cells] == [
        "확인 요청",
        "",
        "2026-12-08",
    ]
    text = PdfReader(BytesIO(pdf)).pages[0].extract_text()
    assert text.count("확인 요청") == 1
    assert "2026-12-08" in text


def test_지출표는_확인한_금액으로_계산하고_미확인은_합산하지_않는다():
    document = Document()
    table = document.add_table(rows=4, cols=4)
    labels = ["분류", "공급가액", "부가세", "합계"]
    for cell, label in zip(table.rows[0].cells, labels, strict=True):
        cell.text = label
    table.cell(3, 0).text = "총액"
    mapping = parse_mapping(
        document,
        {
            "fields": [],
            "repeats": [
                {
                    "section_id": "amounts",
                    "table": 1,
                    "first_row": 2,
                    "last_row": 3,
                    "headers": labels,
                    "expense_totals": {
                        "supply_column": 2,
                        "tax_column": 3,
                        "amount_column": 4,
                        "total_row": 4,
                    },
                }
            ],
        },
        {"amounts"},
    )
    body = {
        "sections": [
            {
                "id": "amounts",
                "text": "",
                "tables": [
                    {
                        "headers": labels,
                        "rows": [
                            ["확정", "1000", "100", "999999"],
                            ["미확정", "2000", "", "2000"],
                        ],
                    }
                ],
            }
        ],
        "followups": [],
    }
    schema = {"sections": ["amounts"], "x-docx-mapping": mapping.model_dump()}
    fill_docx(document, mapping, formal_template_body(body, schema), {})
    rows = [[cell.text for cell in row.cells] for row in document.tables[0].rows]
    assert rows[1][-1] == "1,100"
    assert rows[2][-1] == "확인 필요"
    assert rows[3] == ["총액", "3,000", "확인 필요", "확인 필요"]


def test_반복범위에_고정_안내가_있으면_등록을_거부한다():
    document = open_docx(_docx())
    document.tables[1].cell(2, 0).text = "원본의 고정 안내"
    with pytest.raises(AppError) as error:
        parse_mapping(document, _definition()["x-docx-mapping"], {"summary", "items"})
    assert error.value.info["code"] == "VALIDATION_ERROR"


def test_두번째_행의_열_이름을_후속_페이지에도_반복한다(tmp_path):
    definition = _definition()
    repeat = definition["x-docx-mapping"]["repeats"][0]
    repeat.update(first_row=3, last_row=4)
    document = open_docx(_docx())
    table = document.tables[1]
    from copy import deepcopy

    title_row = deepcopy(table.rows[0]._tr)
    table.rows[0]._tr.addprevious(title_row)
    table.cell(0, 0).text = "최초 페이지 전용 표 제목"
    table.cell(0, 1).text = ""
    data = BytesIO()
    document.save(data)
    body = {
        "sections": [
            {
                "id": "items",
                "order": 1,
                "title": "일감",
                "text": "",
                "tables": [
                    {
                        "headers": ["항목", "결과"],
                        "rows": [
                            [f"반복 행 {n}", "업무 진행 및 결과 기록" * 7]
                            for n in range(110)
                        ],
                    }
                ],
            }
        ],
        "followups": [],
    }
    storage = LocalStorage(tmp_path)
    assets = []
    for role, original in (("markdown", b"# guide"), ("docx", data.getvalue())):
        storage.put(role, original)
        assets.append(TemplateAsset(role, role, sha(original), len(original)))
    runtime = SimpleNamespace(storage=storage, renderer=PdfRenderer(*pdf_font_paths()))
    snapshot = {
        "title": "검증",
        "author": "김 작성자",
        "template_values": {},
        "docx_mapping": definition["x-docx-mapping"],
        "template_section_ids": {"summary", "items"},
        "template_assets": tuple(assets),
    }
    pdf, _ = render_outputs(runtime, snapshot, [("full", body)])["full"]
    pages = PdfReader(BytesIO(pdf)).pages
    assert len(pages) >= 3
    assert all(
        "항목" in page.extract_text() and "결과" in page.extract_text()
        for page in pages
    )
    assert "최초 페이지 전용 표 제목" not in pages[1].extract_text()


@pytest.mark.parametrize("tax_amount", ["", "100"], ids=("unconfirmed", "confirmed"))
def test_정식_본문_pdf_승인은_확정한_금액을_사용한다(
    postgres_database_url, tmp_path, tax_amount
):
    from datetime import timedelta
    from uuid import uuid4

    from app.modules.report.service import new_revision, output_snapshot

    headers = ["구분", "공급가액", "부가세", "합계"]
    definition = {
        "title": "지출",
        "sections": ["expenses"],
        "x-docx-mapping": {
            "fields": [],
            "repeats": [
                {
                    "section_id": "expenses",
                    "table": 1,
                    "first_row": 2,
                    "last_row": 2,
                    "headers": headers,
                    "expense_totals": {
                        "supply_column": 2,
                        "tax_column": 3,
                        "amount_column": 4,
                        "total_row": 3,
                    },
                }
            ],
        },
    }
    document = Document()
    table = document.add_table(rows=3, cols=4)
    for cell, header in zip(table.rows[0].cells, headers, strict=True):
        cell.text = header
    table.cell(2, 0).text = "총액"
    source = BytesIO()
    document.save(source)
    storage = LocalStorage(tmp_path)
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    try:
        with engine.begin() as connection:
            unit_of_work = UnitOfWork(connection)
            owner = unit_of_work.add(
                "users",
                google_sub="expense-owner",
                email="expense@example.test",
                display_name="김 작성자",
                status="active",
                state_version=0,
            )
            reviewer = unit_of_work.add(
                "users",
                google_sub="expense-reviewer",
                email="expense-reviewer@example.test",
                display_name="독립 검토자",
                status="active",
                state_version=0,
            )
            unit_of_work.add(
                "integrations",
                user_id=owner["id"],
                provider="google",
                account_ref="expense-google",
                granted_scopes=["gmail_send"],
                encrypted_credentials={"fixture": True},
                status="active",
            )
            template = register_template(
                unit_of_work,
                "expense_contract",
                1,
                definition,
                markdown_data=b"# Expense",
                docx_data=source.getvalue(),
                storage=storage,
            )
            workflow = unit_of_work.add(
                "workflows", owner_id=owner["id"], start_key=str(uuid4())
            )
            run = unit_of_work.add(
                "workflow_runs",
                workflow_id=workflow["id"],
                owner_id=owner["id"],
                kind="manual",
                status="editing",
                template_id=template["id"],
                settings_snapshot={},
                period_start=unit_of_work.timestamp,
                period_end=unit_of_work.timestamp + timedelta(days=1),
                state_version=0,
            )
            report = unit_of_work.add(
                "reports",
                owner_id=owner["id"],
                workflow_id=workflow["id"],
                known_max_version=0,
                state_version=0,
            )
            body = {
                "sections": [
                    {
                        "id": "expenses",
                        "order": 1,
                        "title": "지출 내역",
                        "text": "",
                        "source_refs": [],
                        "tables": [
                            {
                                "headers": headers,
                                "rows": [["확인", "1000", tax_amount, "999999"]],
                            }
                        ],
                    }
                ],
                "followups": [],
            }
            config = {
                "recipients": [
                    {
                        "email": reviewer["email"],
                        "address_kind": "to",
                        "visible_section_ids": ["expenses"],
                        "attachment_ref_ids": [],
                        "recipient_role": "recipient",
                        "required_recipient": True,
                        "visible_followup_keys": [],
                        "visible_assignee_keys": [],
                        "visible_deadline_keys": [],
                        "visible_source_ref_keys": [],
                        "visible_recipient_emails": [],
                    }
                ],
                "attachment_ref_ids": [],
                "output_format": "pdf",
                "output_source_ids": [],
            }
            formal = new_revision(
                unit_of_work, report, run, body, "지출 검증", config, []
            )
            total = "1,100" if tax_amount else "확인 필요"
            assert formal["body"]["sections"][0]["tables"][0]["rows"][0][3] == total
            assert (
                unit_of_work.get("report_revisions", formal["id"])["body"]
                == formal["body"]
            )
            snapshot = output_snapshot(
                unit_of_work, {"target_id": formal["id"]}, max_recipients=50
            )
            runtime = SimpleNamespace(
                storage=storage,
                renderer=PdfRenderer(*pdf_font_paths()),
                config=SimpleNamespace(max_report_recipients=50),
            )
            pdf, _ = render_outputs(runtime, snapshot, snapshot["projections"])["full"]
            text = PdfReader(BytesIO(pdf)).pages[0].extract_text()
            assert text.count(total) >= 2
            assert "999999" not in text
            unit_of_work.add(
                "active_slots",
                owner_id=owner["id"],
                run_id=run["id"],
                acquired_at=unit_of_work.timestamp,
            )
            unit_of_work.add(
                "review_assignments",
                workflow_id=workflow["id"],
                reviewer_id=reviewer["id"],
                assigned_by=owner["id"],
                assigned_at=unit_of_work.timestamp,
            )
            if not tax_amount:
                edit = start_edit(
                    unit_of_work,
                    owner["id"],
                    {"expected_revision_id": formal["id"], "observed_review_id": None},
                    {"report_id": report["id"]},
                    {},
                    runtime,
                )
                saved = save_draft(
                    unit_of_work,
                    owner["id"],
                    {
                        "expected_revision_id": formal["id"],
                        "expected_draft_version": edit["draft_version"],
                        "draft": {
                            "title": formal["title"],
                            "body": formal["body"],
                            "delivery_config": config,
                        },
                    },
                    {"edit_id": edit["id"]},
                    {},
                    runtime,
                )
                assert saved["draft_version"] == edit["draft_version"] + 1
                assert (
                    unit_of_work.get("edit_sessions", edit["id"])["draft_body"]["body"]
                    == formal["body"]
                )

            prepare_job(unit_of_work, {"target_id": formal["id"]}, runtime)
            output_ids = [
                output["id"]
                for output in unit_of_work.rows(
                    "report_outputs", revision_id=formal["id"]
                )
            ]
            review_item, _, _, _ = request_review(
                unit_of_work,
                owner["id"],
                {"expected_revision_id": formal["id"], "output_ids": output_ids},
                {"report_id": report["id"]},
                {},
                runtime,
            )
            review_row = unit_of_work.get("review_requests", review_item["id"])
            approval_body = {
                "expected_revision_id": formal["id"],
                "expected_config_digest": review_row["config_digest"],
            }
            approval_path = {"review_id": review_item["id"]}
            if not tax_amount:
                with pytest.raises(AppError) as failure:
                    approve(
                        unit_of_work,
                        reviewer["id"],
                        approval_body,
                        approval_path,
                        {},
                        runtime,
                    )
                assert failure.value.info["code"] == "REQUIRED_FIELDS_UNCONFIRMED"
                assert (
                    unit_of_work.one("approvals", review_request_id=review_item["id"])
                    is None
                )
                return
            approve(
                unit_of_work, reviewer["id"], approval_body, approval_path, {}, runtime
            )
            approved = unit_of_work.one(
                "approvals", review_request_id=review_item["id"]
            )
            _, backup_data, _ = backup_snapshot(unit_of_work, formal["id"], owner["id"])
            assert approved["reviewer_id"] == reviewer["id"]
            assert (
                approved["snapshot"]["body"]
                == json.loads(backup_data)["body"]
                == formal["body"]
            )

    finally:
        engine.dispose()


def test_양식_버전별_json_schema가_같은_본문을_다르게_검증한다():
    definition = _definition()
    limits = {
        "type": "object",
        "properties": {
            "sections": {
                "type": "array",
                "contains": {
                    "properties": {
                        "id": {"const": "summary"},
                        "text": {"maxLength": 5},
                    },
                    "required": ["id", "text"],
                },
            }
        },
    }
    body = {
        "sections": [
            {"id": "summary", "text": "사용자가 직접 적은 비고"},
            {"id": "items", "text": ""},
        ],
        "followups": [],
    }
    assert formal_template_body(body, definition) == body
    with pytest.raises(AppError) as error:
        formal_template_body(body, {**definition, "x-report-body-schema": limits})
    assert error.value.info["code"] == "INVALID_CONTENT"


def test_승인전에는_원본_결재란에_지정한_결과를_등록할_수_없다():
    definition = _definition()
    document = open_docx(_docx())
    approvals = document.add_table(rows=2, cols=4)
    labels = ["검토자", "검토일", "결과", "의견"]
    for cell, label in zip(approvals.rows[0].cells, labels, strict=True):
        cell.text = label
    mapping = {**definition["x-docx-mapping"], "approval_table": 3}
    parse_mapping(document, mapping, {"summary", "items"})
    approvals.cell(1, 2).text = "승인 완료"
    with pytest.raises(AppError) as error:
        parse_mapping(document, mapping, {"summary", "items"})
    assert error.value.info["code"] == "VALIDATION_ERROR"


def test_고정_양식의_승인_필수값과_선택_비고를_구분한다():
    definition = {
        "title": "주간보고서",
        "sections": ["department", "author_note"],
        "x-user-authored-sections": ["department", "author_note"],
        "x-docx-mapping": {"fields": [], "repeats": []},
        "x-report-approval-schema": {
            "type": "object",
            "properties": {
                "sections": {
                    "contains": {
                        "required": ["id", "text"],
                        "properties": {
                            "id": {"const": "department"},
                            "text": {"type": "string", "pattern": r"\S"},
                        },
                    },
                },
            },
            "required": ["sections"],
        },
    }
    body = {
        "sections": [
            {"id": "department", "text": ""},
            {"id": "author_note", "text": ""},
        ],
        "followups": [],
    }
    assert formal_template_body(body, definition) == body
    with pytest.raises(AppError) as failure:
        require_confirmed_template_fields(body, definition)
    assert failure.value.info["code"] == "REQUIRED_FIELDS_UNCONFIRMED"

    body["sections"][0]["text"] = "기획팀"
    require_confirmed_template_fields(body, definition)
    assert body["sections"][1]["text"] == ""
