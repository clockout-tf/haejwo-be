"""Require each original native grid to survive source-layout conversion."""

import json
from copy import deepcopy
from datetime import UTC, datetime
from hashlib import sha256
from os import environ
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from app.core.exceptions import AppError
from app.core.template_payload import FLOW_PRINT_LAYOUT
from app.modules.report import flow_body, native_expense
from app.modules.report.bound_document import bind
from app.modules.report.calculations import PreparedInput
from app.modules.report.flow_body import validate_body
from app.modules.report.flow_generation import (
    _seed_native_expense_layout,
    generated_body,
)
from app.modules.report.native_flow import document_facts
from app.use_cases.native_source_layout import convert_source_layout
from tests.test_company_workflows import company_case
from tests.test_native_approved_flow import _approved_original

__all__ = ["company_case"]


@pytest.mark.parametrize(
    "key", ["weekly_report", "periodic_report", "meeting_minutes", "expense_approval"]
)
def test_native_source_masthead_survives_conversion(key):
    definition = convert_source_layout(*_approved_original(key))
    layout = definition[FLOW_PRINT_LAYOUT]
    assert layout.get("header_text") == "해줘  |  업무 문서 양식"
    assert layout["header_style"] == {
        "font_size_pt": 8,
        "foreground": "#5C6874",
        "bold": True,
        "border_style": "none",
    }


def test_native_source_preserves_each_static_row_height():
    definition = convert_source_layout(*_approved_original("expense_approval"))
    styles = definition[FLOW_PRINT_LAYOUT]["tables"]["native_grid_2"]["cell_styles"]
    assert styles["row_1"]["column_1"]["min_row_height_pt"] == 22.7
    assert styles["row_2"]["column_1"]["min_row_height_pt"] == 39.7
    assert styles["row_3"]["column_1"]["min_row_height_pt"] == 22.7


def test_native_headers_keep_docx_minimum_height_and_alignment():
    definition = convert_source_layout(*_approved_original("expense_approval"))
    policies = definition[FLOW_PRINT_LAYOUT]["tables"]
    for key, height in (("native_metadata", 22.7), ("expense_items", 28.35)):
        assert policies[key]["header_style"] == {
            "min_row_height_pt": height,
            "text_align": "center",
            "vertical_align": "middle",
        }
    assert "header_style" not in policies["native_grid_2"]


def test_expense_date_fits_the_source_width_without_changing_its_value():
    from reportlab.pdfbase.pdfmetrics import stringWidth

    from app.modules.report.renderer import PdfRenderer

    definition = convert_source_layout(*_approved_original("expense_approval"))
    layout = definition[FLOW_PRINT_LAYOUT]
    table = next(
        block
        for block in definition["document_spec"]["blocks"]
        if block["id"] == "expense_items"
    )
    column = next(
        column for column in table["columns"] if column["id"] == "expense_date"
    )
    fonts = Path(__file__).resolve().parents[1] / "app/fonts"
    PdfRenderer(
        str(fonts / "NotoSansKR-Regular.ttf"), str(fonts / "NotoSansKR-Bold.ttf")
    )
    page = layout["page"]
    # The region table reserves 6pt on each side and each cell 4pt of padding.
    width = page["width_pt"] - page["margin_left_pt"] - page["margin_right_pt"] - 12
    cell_width = width * column["style"]["column_width_pct"] / 100 - 8
    assert (
        stringWidth("2025-02-04", "NotoSansKR", column["style"]["font_size_pt"])
        <= cell_width
    )


def test_expense_blank_source_rows_are_deletable_and_never_change_facts():
    from tests.test_native_approved_flow import _source

    definition = convert_source_layout(*_approved_original("expense_approval"))
    raw, _ = _source("expense_approval", "가상 영수증", False)
    start = datetime(2025, 2, 1, tzinfo=UTC)
    end = datetime(2025, 3, 1, tzinfo=UTC)
    receipts = native_expense.compute(
        definition,
        [PreparedInput("native_expense_receipts", str(uuid4()), "json", raw)],
        start,
        end,
    )
    metadata = document_facts(
        definition,
        actor_name="작성자",
        created_at=start,
        report_start=start,
        report_end=end,
        zone=ZoneInfo("Asia/Seoul"),
    )
    facts = {**metadata.facts, **receipts.facts}
    body = generated_body(
        definition,
        [],
        {"values": []},
        facts=facts,
        provenance={**metadata.provenance, **receipts.provenance},
    )
    patch = body["layout_patch"]["tables"][0]
    assert patch["row_order"][:2] == ["receipt_1", "receipt_2"]
    assert len(patch["added_row_ids"]) == 2
    assert len(patch["row_order"]) == 4
    assert facts["expense_total"]["rows"]["total"]["total_krw"]["value"] == 14600
    doc = bind(
        definition,
        body,
        revision_id=str(uuid4()),
        template_id=str(uuid4()),
        editable=True,
    )
    table = next(block for block in doc["blocks"] if block["id"] == "expense_items")
    assert all(
        not cell["editable"] and cell["text"] == ""
        for cell in table["cells"]
        if cell["row_id"] in patch["added_row_ids"]
    )

    draft = deepcopy(flow_body.editable_body(body))
    deleted = draft["layout_patch"]["tables"][0]["added_row_ids"].pop()
    draft["layout_patch"]["tables"][0]["row_order"].remove(deleted)
    saved = flow_body.merge_edit(body, draft, definition)
    reopened = bind(
        definition,
        saved,
        revision_id=str(uuid4()),
        template_id=str(uuid4()),
        editable=True,
    )
    table = next(
        block for block in reopened["blocks"] if block["id"] == "expense_items"
    )
    assert deleted not in table["row_ids"]
    assert saved["data"]["facts"] == facts

    forged = deepcopy(draft)
    forged["facts"] = {"expense_items": "forged"}
    with pytest.raises(AppError):
        flow_body.merge_edit(body, forged, definition)
    forged = deepcopy(draft)
    target = forged["layout_patch"]["tables"][0]
    target["custom_cells"].append(
        {
            "row_id": target["added_row_ids"][0],
            "column_id": "total_krw",
            "authored_field_id": "custom_forged",
        }
    )
    forged["authored"]["custom_forged"] = "999999"
    with pytest.raises(AppError):
        flow_body.merge_edit(body, forged, definition)

    forged = deepcopy(draft)
    forged["layout_patch"]["tables"][0]["row_order"].remove("receipt_1")
    with pytest.raises(AppError):
        flow_body.merge_edit(body, forged, definition)

    legacy = deepcopy(definition)
    legacy["facts_schema"]["properties"]["expense_details"]["properties"]["order"].pop(
        "default"
    )
    old_body = generated_body(
        legacy,
        [],
        {"values": []},
        facts=facts,
        provenance={**metadata.provenance, **receipts.provenance},
    )
    assert old_body["layout_patch"]["tables"] == []


def test_expense_seed_preserves_many_receipts_and_avoids_id_collisions():
    definition = convert_source_layout(*_approved_original("expense_approval"))
    source = {"expense_details": {"order": ["source_empty_2"], "rows": {}}}
    layout = _seed_native_expense_layout(definition, source, flow_body.empty_layout())
    patch = layout["tables"][0]
    assert patch["row_order"][0] == "source_empty_2"
    assert len(patch["row_order"]) == len(set(patch["row_order"])) == 4
    assert len(patch["added_row_ids"]) == 3
    many = {
        "expense_details": {
            "order": [f"receipt_{index}" for index in range(5)],
            "rows": {},
        }
    }
    assert (
        _seed_native_expense_layout(definition, many, flow_body.empty_layout())
        == flow_body.empty_layout()
    )


@pytest.mark.parametrize(
    ("key", "count"),
    [
        ("weekly_report", 7),
        ("periodic_report", 13),
        ("meeting_minutes", 9),
        ("expense_approval", 5),
    ],
)
def test_native_source_tables_remain_tables(key, count):
    definition = convert_source_layout(*_approved_original(key))
    blocks = definition["document_spec"]["blocks"]
    tables = [block for block in blocks if block["kind"] == "table"]
    # Expense subtotal is a contiguous footer of its source table.
    assert len(tables) == count + (key == "expense_approval")
    assert "approval_record" in {block["id"] for block in tables}
    assert (
        definition[FLOW_PRINT_LAYOUT]["tables"]["approval_record"]["header_background"]
        == "#F0F3F5"
    )
    assert all("row_source" in block for block in tables)
    assert not any(block["kind"] == "field" for block in blocks)


def test_native_metadata_mixes_locked_source_and_authored_cell_refs():
    definition = convert_source_layout(*_approved_original("weekly_report"))
    end = datetime(2025, 2, 10, tzinfo=UTC)
    calculated = document_facts(
        definition,
        actor_name="가상 작성자",
        created_at=end,
        report_start=end,
        report_end=end,
        zone=ZoneInfo("Asia/Seoul"),
    )
    body = generated_body(
        definition,
        [],
        {"values": []},
        facts=calculated.facts,
        provenance=calculated.provenance,
    )
    body["data"]["authored"]["department"] = "가상 부서"
    document = bind(
        definition,
        body,
        revision_id=str(uuid4()),
        template_id=str(uuid4()),
        editable=True,
    )
    metadata = next(
        block for block in document["blocks"] if block["id"] == "native_metadata"
    )
    author, department, date = metadata["cells"]
    assert author["text"] == "가상 작성자" and not author["editable"]
    assert date["text"] == "2025-02-10" and not date["editable"]
    assert department["text"] == "가상 부서" and department["editable"]
    assert department["edit_target"] == {"kind": "field", "field_id": "department"}
    assert author["evidence_ids"] and date["evidence_ids"]
    approval = next(
        block for block in document["blocks"] if block["id"] == "approval_record"
    )
    assert len(approval["cells"]) == 4
    assert all(
        not cell["editable"] and cell["text"] == "" for cell in approval["cells"]
    )


@pytest.mark.parametrize(
    "key", ["weekly_report", "periodic_report", "meeting_minutes", "expense_approval"]
)
def test_native_source_version_preserves_old_registration_and_worker_pdf(
    company_case, monkeypatch, capsys, key
):
    from io import BytesIO

    from pypdf import PdfReader

    from app.platform.database.store import UnitOfWork
    from tests.test_native_approved_flow import CASES, _case_writer, _cli, _source
    from tests.test_public_flow_template import _export, _generate_report

    request, _, runtime = company_case
    legacy = _cli(monkeypatch, capsys, runtime, key)
    prior = _cli(monkeypatch, capsys, runtime, key, "--native-flow")
    with runtime.engine.begin() as connection:
        old_schema = UnitOfWork(connection).get("report_templates", prior["id"])[
            "schema"
        ]
    source = _cli(
        monkeypatch, capsys, runtime, key, "--native-flow", "--native-source-layout"
    )
    assert source["version"] == prior["version"] + 1
    assert len({legacy["id"], prior["id"], source["id"]}) == 3
    assert (
        _cli(
            monkeypatch, capsys, runtime, key, "--native-flow", "--native-source-layout"
        )
        == source
    )
    with runtime.engine.begin() as connection:
        assert (
            UnitOfWork(connection).get("report_templates", prior["id"])["schema"]
            == old_schema
        )
    monkeypatch.setattr(runtime.adapters, "generate", _case_writer(CASES[key][0]))
    raw, upload = _source(key, "가상 원본 표 대조", False)
    report, run, revision = _generate_report(
        request, runtime, source["id"], raw, scope={}, **upload
    )
    tables = [
        block for block in revision["document"]["blocks"] if block["kind"] == "table"
    ]
    assert any(table["id"] == "native_metadata" for table in tables)
    assert any(table["id"] == "approval_record" for table in tables)
    metadata = next(table for table in tables if table["id"] == "native_metadata")
    assert metadata["cells"][0]["text"] == "alice"
    assert not metadata["cells"][0]["editable"]
    pdf, checksum = _export(request, runtime, report, run, revision["id"])
    text = "\n".join(page.extract_text() for page in PdfReader(BytesIO(pdf)).pages)
    assert "해줘|업무문서양식" in "".join(text.split())
    assert "가상 원본 표 대조" in text and "검토·결재자" in text
    if key == "weekly_report":
        assert text.count("보고 기간") == 1
        assert text.count("차주 계획 (선택)") == 1
        assert "표시할 행이 없습니다." not in text
    if key == "expense_approval":
        assert "14,600" in text
        facts = revision["body"]["data"]["facts"]
        assert (
            facts["expense_items"]["rows"]["total"]
            == facts["expense_total"]["rows"]["total"]
        )
        assert "total" not in facts["expense_details"]["order"]
    if destination := environ.get("HAEJWO_NATIVE_PRINT_EVIDENCE"):
        folder = Path(destination)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / (key + ".pdf")).write_bytes(pdf)
        (folder / (key + ".json")).write_text(
            json.dumps(
                {
                    "kind": "ACTUAL_HTTP_AND_PDF_WORKER",
                    "pdf_sha256": checksum,
                    "source_docx_sha256": sha256(
                        _approved_original(key)[2]
                    ).hexdigest(),
                    "pages": len(PdfReader(BytesIO(pdf)).pages),
                    "source_masthead_present": True,
                    "legacy_schema_unchanged": True,
                },
                indent=2,
            )
            + "\n"
        )


def test_native_source_title_column_widths_and_empty_table_blueprint_survive():
    definition = convert_source_layout(*_approved_original("weekly_report"))
    blocks = definition["document_spec"]["blocks"]
    assert (
        blocks[0]["id"] == "native_title" and blocks[0]["text"] == "주간보고서 (개인)"
    )
    assert definition[FLOW_PRINT_LAYOUT]["title_block_id"] == "native_title"
    widths = definition[FLOW_PRINT_LAYOUT]["tables"]["native_metadata"][
        "column_widths_pct"
    ]
    assert widths["column_1"] != widths["column_2"]
    end = datetime(2025, 2, 10, tzinfo=UTC)
    metadata = document_facts(
        definition,
        actor_name="작성자",
        created_at=end,
        report_start=end,
        report_end=end,
        zone=ZoneInfo("Asia/Seoul"),
    )
    body = generated_body(
        definition,
        [],
        {"values": []},
        facts=metadata.facts,
        provenance=metadata.provenance,
    )
    for name in ("previous_week_tasks", "current_week_tasks"):
        rows = body["data"]["authored"][name]
        assert len(rows["order"]) == 3
        assert all(
            value == "" for row in rows["rows"].values() for value in row.values()
        )


def test_native_generation_preserves_writer_rows_and_allows_later_deletion():
    definition = convert_source_layout(*_approved_original("weekly_report"))
    end = datetime(2025, 2, 10, tzinfo=UTC)
    calculated = document_facts(
        definition,
        actor_name="작성자",
        created_at=end,
        report_start=end,
        report_end=end,
        zone=ZoneInfo("Asia/Seoul"),
    )
    generated = {
        "order": ["source_row_2"],
        "rows": {"source_row_2": {"column_1": "진행", "column_2": "작성된 업무"}},
    }
    result = {
        "values": [
            {
                "field_id": "previous_week_tasks",
                "value_json": json.dumps(generated, ensure_ascii=False),
                "evidence_keys": [],
            }
        ]
    }
    body = generated_body(
        definition, [], result, facts=calculated.facts, provenance=calculated.provenance
    )
    rows = body["data"]["authored"]["previous_week_tasks"]
    assert rows["order"] == ["source_row_2", "source_row_3", "source_row_4"]
    assert rows["rows"]["source_row_2"] == generated["rows"]["source_row_2"]
    assert rows["rows"]["source_row_3"] == {"column_1": "", "column_2": ""}
    rows["order"].remove("source_row_3")
    del rows["rows"]["source_row_3"]
    validate_body(body, definition)
    assert rows["order"] == ["source_row_2", "source_row_4"]

    legacy = deepcopy(definition)
    legacy["authored_schema"]["properties"]["previous_week_tasks"].pop("default")
    old_body = generated_body(
        legacy, [], result, facts=calculated.facts, provenance=calculated.provenance
    )
    assert old_body["data"]["authored"]["previous_week_tasks"] == generated

    many = {
        "order": [f"written_{index}" for index in range(4)],
        "rows": {
            f"written_{index}": {"column_1": str(index), "column_2": "업무"}
            for index in range(4)
        },
    }
    result["values"][0]["value_json"] = json.dumps(many, ensure_ascii=False)
    many_body = generated_body(
        definition, [], result, facts=calculated.facts, provenance=calculated.provenance
    )
    assert many_body["data"]["authored"]["previous_week_tasks"] == many


def test_native_source_new_version_keeps_previous_source_snapshot(
    company_case, monkeypatch, capsys
):
    from app.core.exceptions import AppError
    from app.platform.database.store import UnitOfWork
    from app.use_cases.native_flow_templates import register_native_flow
    from tests.test_native_approved_flow import _cli

    _, _, runtime = company_case
    key = "weekly_report"
    _cli(monkeypatch, capsys, runtime, key)
    _cli(monkeypatch, capsys, runtime, key, "--native-flow")
    first = _cli(
        monkeypatch, capsys, runtime, key, "--native-flow", "--native-source-layout"
    )
    with runtime.engine.begin() as connection:
        before = UnitOfWork(connection).get("report_templates", first["id"])["schema"]
    next_version = first["version"] + 1
    options = (
        "--native-flow",
        "--native-source-layout",
        "--native-source-version",
        str(next_version),
    )
    second = _cli(monkeypatch, capsys, runtime, key, *options)
    assert second["version"] == next_version and second["id"] != first["id"]
    assert _cli(monkeypatch, capsys, runtime, key, *options) == second
    with runtime.engine.begin() as connection:
        assert (
            UnitOfWork(connection).get("report_templates", first["id"])["schema"]
            == before
        )
    with pytest.raises(AppError) as error:
        register_native_flow(
            runtime,
            *_approved_original(key),
            source_layout=True,
            source_version=first["version"] - 1,
        )
    assert error.value.status == 422


def test_native_source_palette_footer_and_section_breaks_come_from_docx():
    definition = convert_source_layout(*_approved_original("meeting_minutes"))
    profile = definition[FLOW_PRINT_LAYOUT]
    assert profile["theme"]["foreground"] == "#23313E"
    assert profile["theme"]["accent"] == "#4F81BD"
    assert profile["theme"]["title_size_pt"] == 25
    assert profile["footer_text"].startswith("회의록  |")
    assert profile["footer_align"] == "right"
    assert profile["footer_style"]["border_style"] == "none"
    assert profile["footer_style"]["foreground"] == "#5C6874"
    assert profile["header_style"]["border_style"] == "none"
    assert sum(bool(row.get("page_break_before")) for row in profile["rows"]) == 1
    blocks = {block["id"]: block for block in definition["document_spec"]["blocks"]}
    assert blocks["approval_record"]["style"]["min_row_height_pt"] == 34
