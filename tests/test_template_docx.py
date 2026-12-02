from io import BytesIO
from types import SimpleNamespace

import pytest
from docx import Document
from pypdf import PdfReader

from app.core.exceptions import AppError
from app.modules.report.docx_output import fill_docx
from app.modules.report.renderer import PdfRenderer
from app.modules.report.service import project_output, render_outputs
from app.modules.settings.template_assets import TemplateAsset
from app.modules.settings.templates import register_template
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork, create_engine
from app.platform.docx_output import open_docx, parse_mapping
from app.platform.storage.files import LocalStorage, sha
from tests.fixtures.pdf_fonts import nanum_font_paths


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


def test_기존_양식에_매핑을_최초_연결하고_공개_조회에서_숨긴다(
    postgres_database_url, tmp_path
):
    definition = _definition()
    public_schema = {key: definition[key] for key in ("title", "sections")}
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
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
            result = _register(unit_of_work, LocalStorage(tmp_path), definition)
            assert result["id"] == original["id"]
            assert result["schema"] == public_schema
            assert (
                unit_of_work.get("report_templates", original["id"])["schema"]
                == definition
            )
            definition["x-docx-mapping"]["repeats"][0]["source_table"] = 2
            with pytest.raises(AppError) as conflict:
                _register(unit_of_work, LocalStorage(tmp_path), definition)
            assert conflict.value.info["code"] == "IDEMPOTENCY_CONFLICT"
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
    renderer = PdfRenderer(*nanum_font_paths())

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
    pdf = PdfRenderer(*nanum_font_paths()).render(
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
    fill_docx(
        document,
        mapping,
        {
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
        },
        {},
    )
    rows = [[cell.text for cell in row.cells] for row in document.tables[0].rows]
    assert rows[1][-1] == "1,100"
    assert rows[2][-1] == "확인 필요"
    assert rows[3] == ["총액", "3,000", "확인 필요", "확인 필요"]
