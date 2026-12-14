"""D06-01 preserves source meaning while avoiding repeated layout content."""

import json
from pathlib import Path

from app.core.contracts import SCHEMAS, validate
from app.core.template_payload import public_template_schema
from app.modules.report.flow_print_layout import validate_profile
from app.modules.report.public_calculations.bindings import ReportValues, _rows

ROOT = Path(__file__).resolve().parents[1]


def _read(relative_path):
    return json.loads((ROOT / relative_path).read_text())


def test_position_points_keep_source_booth_labels_and_original_facts():
    definition = _read("tests/fixtures/reports/D06-01-definition.json")
    mapping = _read("app/modules/report/public_calculations/D06-01.bindings.json")
    values = ReportValues(
        {},
        {},
        {
            "booth-scatter": [
                {"label": "09", "x": 31.2, "y": 4.5},
                {"label": "20", "x": 28.1, "y": 2.7},
            ]
        },
    )
    points = _rows(mapping["fields"]["source_position_points"], values, "proof")
    assert [points["rows"][key]["category"]["value"] for key in points["order"]] == [
        "09",
        "20",
    ]
    assert [points["rows"][key]["x"]["value"] for key in points["order"]] == [
        "31.2",
        "28.1",
    ]
    assert "chart_4_0_points" in definition["facts_schema"]["properties"]
    chart = next(
        b for b in definition["document_spec"]["blocks"] if b["id"] == "chart_4_0"
    )
    assert chart["row_source"]["field_id"] == "source_position_points"


def test_layout_preserves_quality_and_source_without_duplicate_content():
    definition = _read("tests/fixtures/reports/D06-01-definition.json")
    profile = _read("app/use_cases/print_layouts/D06-01.json")["print_layout"]
    validate(SCHEMAS["TemplateDefinition"], public_template_schema(definition))
    validate_profile(profile, definition["document_spec"])
    block_ids = {block["id"] for block in definition["document_spec"]["blocks"]}
    assert {
        "quality_caption",
        "events_note",
        "quality_note",
        "p02_sources",
        "p03_line003",
    } <= block_ids
    assert (
        not {
            "source_p08_t0006",
            "source_p09_t0021",
            "source_p09_t0022",
            "source_p09_t0023",
            "source_p09_t0025",
        }
        & block_ids
    )
    assert profile["footer_block_ids"] == [
        "footer_brand",
        "p01_line004",
        "footer_source_label",
    ]
    assert profile["block_layouts"]["p04_line003"]["min_height_pt"] == 16
    assert profile["charts"]["chart_4_0"]["quadrant_labels"] == [
        "몰입형",
        "유입·체류형",
        "개선 검토형",
        "유입형",
    ]
