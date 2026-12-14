"""Regression checks for declared display options and variable section counts."""

from io import BytesIO

import pytest
from pypdf import PdfReader

from app.modules.report.bound_document import (
    _cell_display,
    _display_date,
    _negative_foreground,
    _section_intro,
    _section_outro,
)
from app.modules.report.flow_print_layout import repeat_table_instance_id
from app.modules.report.numeric_display import format_numeric_value
from tests.test_flow_pdf_pages import document, output, text_block


@pytest.mark.parametrize(
    ("value", "expected"),
    [(0, "00"), (5, "05"), (12, "12"), (100, "100"), (1000, "1,000")],
)
def test_doc_count_is_a_padded_integer(value, expected):
    assert (
        format_numeric_value(value, minimum_integer_digits=2, thousands_separator=True)
        == expected
    )


@pytest.mark.parametrize(
    ("value", "numeric", "expected"),
    [
        ({"status": "available", "value": "-928.5"}, True, {"foreground": "#A34532"}),
        ({"status": "available", "value": "-0.001"}, True, {"foreground": "#A34532"}),
        ({"status": "available", "value": "0"}, True, {}),
        ({"status": "available", "value": "2417.2"}, True, {}),
        ({"status": "not_observed", "value": None}, True, {}),
        ("판단 문장 -928.5건도 수정합니다", False, {}),
    ],
)
def test_declared_negative_color_uses_raw_value_and_preserves_missing_and_prose(
    value, numeric, expected
):
    column = {"negative_foreground": "#A34532"}
    assert _negative_foreground(column, value, numeric) == expected
    assert _negative_foreground({}, value, numeric) == {}


@pytest.mark.parametrize(
    ("value", "places", "expected"),
    [
        ("3.330441", 2, "3.33"),
        ("5", 1, "5.0"),
        ("39.96", 1, "40.0"),
        ("40.01657", 1, "40.0"),
        ("-0.001", 2, "0.00"),
        ("-1.225", 2, "-1.23"),
        ("0.9335", 3, "0.934"),
        ("1300.995", 2, "1,301.00"),
    ],
)
def test_explicit_decimal_places(value, places, expected):
    assert (
        format_numeric_value(value, fixed_decimals=places, thousands_separator=True)
        == expected
    )


def test_dates_keep_real_boundaries_and_convert_to_kst():
    assert (
        _display_date("2024-02-29T15:00:00+00:00", "inclusive_end_dotted")
        == "2024.02.29"
    )
    assert _display_date("2025-01-01", "inclusive_end_day") == "2024-12-31"
    assert (
        _display_date("2025-09-02T04:57:22Z", "kst_timestamp") == "2025-09-02 13:57:22"
    )


def test_day_ticks_and_hidden_axis_title_preserve_all_observations():
    from reportlab.graphics.shapes import String

    from app.modules.report.flow_charts import draw
    from app.modules.report.renderer import PdfRenderer
    from tests.fixtures.pdf_fonts import pdf_font_paths

    PdfRenderer(*pdf_font_paths())
    points = [
        {"id": str(day), "x": f"2025-01-{day:02}", "ys": [str(day)]}
        for day in range(1, 32)
    ]
    block = {
        "id": "daily",
        "chart_kind": "line",
        "points": points,
        "series_labels": ["이벤트"],
        "x_label": "일",
        "y_label": "건",
        "style": {},
    }
    policy = {
        "x_date_presentation": "day_of_month",
        "x_tick_calendar_days": 5,
        "show_legend": False,
    }
    drawing = draw(block, 450, policy)
    numeric_labels = [
        item
        for item in drawing.contents
        if isinstance(item, String) and item.text.isdigit()
    ]
    tick_baseline = min(item.y for item in numeric_labels)
    labels = [item.text for item in drawing.contents if isinstance(item, String)]
    assert [item.text for item in numeric_labels if item.y == tick_baseline] == [
        "1",
        "5",
        "10",
        "15",
        "20",
        "25",
        "30",
        "31",
    ]
    assert "일" in labels
    assert len(block["points"]) == 31
    hidden = draw(block, 450, {**policy, "show_x_label": False})
    assert "일" not in [
        item.text for item in hidden.contents if isinstance(item, String)
    ]


@pytest.mark.parametrize("mode", ["stacked_bar", "horizontal_bar"])
def test_numeric_axis_title_visibility_does_not_remove_value_labels(mode):
    from reportlab.graphics.shapes import String

    from app.modules.report.flow_charts import draw
    from app.modules.report.renderer import PdfRenderer
    from tests.fixtures.pdf_fonts import pdf_font_paths

    PdfRenderer(*pdf_font_paths())
    block = {
        "id": "bar",
        "chart_kind": "stacked_bar" if mode == "stacked_bar" else "inline_bars",
        "points": [{"id": "a", "x": "A", "ys": ["12"]}],
        "series_labels": ["Count"],
        "x_label": "Axis title",
        "y_label": "Numeric axis title",
        "style": {},
    }
    policy = {"show_x_label": False, "show_value_labels": True, "show_legend": False}
    if mode == "horizontal_bar":
        policy.update(
            render_mode=mode,
            axis_contract={"x": {"bounds": [0, None], "integral": True}},
        )
    drawing = draw(block, 450, policy)
    labels = [item.text for item in drawing.contents if isinstance(item, String)]
    assert "Axis title" not in labels
    assert "Numeric axis title" not in labels
    assert "A" in labels
    assert any("12" in label for label in labels)


def test_missing_marker_does_not_swallow_zero():
    column = {"role": "fact", "not_applicable_marker": "—"}
    assert _cell_display("0", column, {"status": "available", "value": 0}, {}) == "0"
    assert (
        _cell_display("누락", column, {"status": "missing", "value": None}, {})
        == "누락"
    )
    assert _cell_display("해당 없음", column, {"status": "not_applicable"}, {}) == "—"


def test_unobserved_marker_preserves_other_states_and_legacy_display():
    column = {"role": "fact", "not_observed_marker": "—"}
    value = {"status": "not_observed", "value": None}
    assert _cell_display("미관측", column, value, {}) == "—"
    assert value == {"status": "not_observed", "value": None}
    assert _cell_display("미관측", {"role": "fact"}, value, {}) == "미관측"
    for status, text in [
        ("available", "0"),
        ("missing", "누락"),
        ("not_applicable", "해당 없음"),
    ]:
        assert _cell_display(text, column, {"status": status, "value": 0}, {}) == text


@pytest.mark.parametrize(
    ("ratio", "expected"), [(86.75, "86.8%"), (0, "0.0%"), (None, None)]
)
def test_dwell_annotation_is_percentage_while_quantiles_remain_minutes(ratio, expected):
    import json
    from pathlib import Path

    from app.modules.report.public_calculations.bindings import ReportValues, _rows

    mapping = json.loads(
        (
            Path(__file__).resolve().parents[1]
            / "app/modules/report/public_calculations/D06-01.bindings.json"
        ).read_text()
    )["fields"]["chart_5_0_points"]
    binding = {
        **mapping,
        "columns": {**mapping["columns"], **mapping["extension_columns"]},
    }
    original = {
        "label": "부스 09",
        "display_label": "09 부스",
        "q25": 2,
        "q75": 12,
        "median": 6.5,
        "five_plus": ratio,
    }
    result = _rows(
        binding, ReportValues({}, {}, {"booth-distribution": [original]}), "proof"
    )
    cells = result["rows"][result["order"][0]]
    assert cells["value_label"]["value"] == expected
    assert cells["median"]["value"] == "6.5"
    assert original["five_plus"] == ratio


@pytest.mark.parametrize(
    ("total", "primary", "expected"),
    [
        (0, 0, []),
        (1, 0, ["후속 1/1"]),
        (1, 3, ["초기 1/1"]),
        (5, 3, ["초기 1/2", "초기 2/2", "후속 1/1"]),
        (10, 4, ["초기 1/2", "초기 2/2", "후속 1/3", "후속 2/3", "후속 3/3"]),
    ],
)
def test_sections_follow_primary_count_without_sorting(total, primary, expected):
    spec = dict(
        id="cards",
        visibility_group="content",
        section_headings=dict(
            primary_rows="selected",
            primary_heading="초기",
            following_heading="후속",
            items_per_section=2,
            heading_style={},
            caption="안내",
            caption_style={},
        ),
    )
    order = [f"row-{total - i}" for i in range(total)]
    data = {"authored": {"selected": {"order": order[:primary], "rows": {}}}}
    groups = [_section_intro(spec, data, order, index) for index in range(total)]
    assert [pair[0]["text"] for pair in groups if pair] == expected
    assert all(not child["editable"] for pair in groups for child in pair)


@pytest.mark.parametrize(
    ("total", "primary", "expected_end_indices"),
    [
        (0, 0, []),
        (1, 0, [0]),
        (1, 1, [0]),
        (3, 1, [0, 2]),
        (5, 3, [1, 2, 4]),
        (10, 4, [1, 3, 5, 7, 9]),
        (2, 3, [1]),
    ],
)
def test_section_footers_follow_primary_and_following_boundaries(
    total, primary, expected_end_indices
):
    footer_text = "원본 노트"
    spec = dict(
        id="cards",
        visibility_group="content",
        section_headings=dict(
            primary_rows="selected",
            items_per_section=2,
            footer=dict(text=footer_text, style={"font_size_pt": 8}),
        ),
    )
    order = [f"row-{total - i}" for i in range(total)]
    data = {"authored": {"selected": {"order": order[:primary], "rows": {}}}}
    blocks = [_section_outro(spec, data, order, index) for index in range(total)]
    actual_end_indices = [index for index, group in enumerate(blocks) if group]

    assert actual_end_indices == expected_end_indices
    for index in expected_end_indices:
        (footer,) = blocks[index]
        assert footer["text"] == footer_text
        assert footer["content_role"] == "fixed"
        assert footer["style"] == {"font_size_pt": 8}
        assert footer["id"] == repeat_table_instance_id(
            "cards", "section:footer", order[index]
        )


def test_section_without_footer_keeps_repeat_items_unchanged():
    spec = dict(
        id="cards",
        visibility_group="content",
        section_headings=dict(
            primary_rows="selected",
            items_per_section=2,
        ),
    )
    data = {"authored": {"selected": {"order": [], "rows": {}}}}

    assert _section_outro(spec, data, ["row-1"], 0) == []


@pytest.mark.parametrize("pages", [1, 9, 10, 100])
def test_actual_pdf_numbering_across_page_boundaries(pages):
    blocks = [text_block(f"item{i}", f"page {i}") for i in range(pages)]
    rows = [
        dict(
            page_break_before=bool(i),
            regions=[dict(width_pct=100, block_ids=[b["id"]])],
        )
        for i, b in enumerate(blocks)
    ]
    pdf = PdfReader(
        BytesIO(
            output(
                document(
                    blocks,
                    rows=rows,
                    footer_text="출처",
                    page_number_format="padded_page_total",
                )
            )
        )
    )
    assert len(pdf.pages) == pages
    for i, page in enumerate(pdf.pages, 1):
        assert f"{i:02} / {pages:02}" in page.extract_text()


@pytest.mark.parametrize(("number", "expected"), [("3.334", "3.33"), ("0", "0.00")])
def test_column_unit_override_preserves_raw_measurement_and_legacy_default(
    number, expected
):
    import json
    from copy import deepcopy
    from pathlib import Path
    from uuid import uuid4

    from app.core.contracts import SCHEMAS, validate
    from app.core.template_payload import FLOW_PRINT_LAYOUT, public_template_schema
    from app.modules.report.bound_document import bind
    from app.modules.report.flow_body import empty_layout

    definition = json.loads(
        (
            Path(__file__).parent / "fixtures/reports/D06-01-current-definition.json"
        ).read_text()
    )
    definition[FLOW_PRINT_LAYOUT] = {"version": 1}
    table = next(
        block
        for block in definition["document_spec"]["blocks"]
        if block["id"] == "p09-table0"
    )
    column = next(item for item in table["columns"] if item["id"] == "dwell")
    column.pop("display_unit_label", None)
    column["fixed_decimals"] = 2
    body = {"layout_patch": empty_layout(), "data": deepcopy(definition["sample_data"])}
    body["data"]["authored_evidence"] = {}
    records = body["data"]["facts"][table["row_source"]["field_id"]]
    row_id = records["order"][0]
    records["rows"][row_id]["dwell"].update(
        value=number, unit="minute", status="available"
    )
    before = deepcopy(body)
    for suffix, text in ((None, expected + "분"), ("", expected)):
        if suffix is not None:
            column["display_unit_label"] = suffix
        validate(SCHEMAS["TemplateDefinition"], public_template_schema(definition))
        document = bind(
            definition,
            body,
            revision_id=str(uuid4()),
            template_id=str(uuid4()),
            editable=True,
        )
        bound = next(
            block for block in document["blocks"] if block["id"] == table["id"]
        )
        cell = next(
            cell
            for cell in bound["cells"]
            if cell["row_id"] == row_id and cell["column_id"] == "dwell"
        )
        assert cell["text"] == text
        assert not cell["editable"]
        assert body == before


@pytest.mark.parametrize(
    ("short_id", "source_name", "expected"),
    [
        ("10", "클라우드 부스 10", "10 클라우드 부스"),
        ("10", "제품 20", "10 제품 20"),
        ("10", "제품10", "10 제품10"),
    ],
)
def test_booth_display_deduplicates_only_the_exact_known_identifier(
    short_id, source_name, expected
):
    from app.modules.report.public_calculations.learning_display import (
        format_booth_label,
    )

    assert format_booth_label(short_id, source_name) == expected


def test_d11_03_시나리오_표시값만_반올림하고_원시_계산값은_유지한다():
    import csv
    import json
    from datetime import UTC, datetime
    from decimal import Decimal
    from io import StringIO
    from pathlib import Path
    from uuid import UUID

    from app.modules.report.calculations import PreparedInput
    from app.modules.report.domain_calculations import compute

    definition = json.loads(
        (Path(__file__).parent / "fixtures/reports/D11-03-definition.json").read_text(
            encoding="utf-8"
        )
    )
    definition["calculation_plan"]["rule_version"] = 2
    shared = {
        "usage_date": "2025-01-02",
        "invoice_month": "2025-01",
        "account_id": "account",
        "region": "region",
        "tag_team": "team",
        "usage_amount": "1",
    }
    raw_rows = [
        {
            **shared,
            "line_item_id": "storage-1",
            "project_id": "storage-project",
            "service": "CloudStorage",
            "sku": "standard",
            "cost": "123456789.0123",
            "resource_id": "storage-resource",
            "tag_env": "Prod",
        },
        {
            **shared,
            "line_item_id": "compute-1",
            "project_id": "compute-project",
            "service": "AmazonEC2",
            "sku": "instance",
            "cost": "234567890.1234",
            "resource_id": "compute-resource",
            "tag_env": "Dev",
        },
        {
            **shared,
            "line_item_id": "other-1",
            "project_id": "other-project",
            "service": "AmazonS3",
            "sku": "request",
            "cost": "3456789.8765",
            "resource_id": "other-resource",
            "tag_env": "Prod",
        },
    ]
    mart_rows = [
        {
            **{
                key: value
                for key, value in row.items()
                if key
                not in {"line_item_id", "sku", "usage_amount", "cost", "resource_id"}
            },
            "total_cost": row["cost"],
            "line_item_count": "1",
        }
        for row in raw_rows
    ]

    def input_bytes(role_id, rows):
        role = next(
            item
            for item in definition["calculation_plan"]["input_roles"]
            if item["id"] == role_id
        )
        stream = StringIO()
        writer = csv.DictWriter(
            stream, fieldnames=[column["name"] for column in role["columns"]]
        )
        writer.writeheader()
        writer.writerows(rows)
        return stream.getvalue().encode("utf-8")

    sources = [
        PreparedInput(
            "finops_billing_raw",
            str(UUID(int=1)),
            "csv",
            input_bytes("finops_billing_raw", raw_rows),
        ),
        PreparedInput(
            "finops_cost_mart_daily",
            str(UUID(int=2)),
            "csv",
            input_bytes("finops_cost_mart_daily", mart_rows),
        ),
    ]
    calculated = compute(
        definition,
        sources,
        {"month": "2025-01"},
        datetime.fromisoformat("2025-01-01T00:00:00+09:00"),
        datetime.fromisoformat("2025-02-01T00:00:00+09:00"),
        analysis_at=datetime(2025, 2, 1, tzinfo=UTC),
    )
    facts = calculated.facts
    scenarios = {
        "보수": (Decimal("5"), Decimal("10"), "29,629,628.46", "8.20%"),
        "기본": (Decimal("10"), Decimal("15"), "47,530,862.42", "13.15%"),
        "공격": (Decimal("15"), Decimal("20"), "65,432,096.38", "18.10%"),
    }
    storage_total = Decimal("123456789.0123")
    compute_total = Decimal("234567890.1234")
    total = sum((Decimal(row["cost"]) for row in raw_rows), Decimal(0))

    part_rows = facts["scenario_parts"]["rows"].values()
    total_rows = facts["scenario_totals"]["rows"].values()
    part_by_label = {row["label"]["value"]: row for row in part_rows}
    totals_by_label = {row["label"]["value"]: row for row in total_rows}
    assert set(part_by_label) == set(scenarios)
    assert set(totals_by_label) == set(scenarios)
    for label, (
        storage_rate,
        compute_rate,
        saving_label,
        share_label,
    ) in scenarios.items():
        part = part_by_label[label]
        totals = totals_by_label[label]
        expected_storage = storage_total * storage_rate / 100
        expected_compute = compute_total * compute_rate / 100
        expected_saving = expected_storage + expected_compute
        expected_share = expected_saving / total * 100

        assert part["saving_label"]["value"] == saving_label
        assert part["share_label"]["value"] == share_label
        assert part["rate_label"]["value"] == (f"{storage_rate}% / {compute_rate}%")
        assert Decimal(part["storage"]["value"]) == expected_storage
        assert Decimal(part["compute"]["value"]) == expected_compute
        assert Decimal(totals["saving"]["value"]) == expected_saving
        assert Decimal(totals["share"]["value"]) == expected_share
        assert Decimal(totals["after"]["value"]) == total - expected_saving
        for label in ("saving_label", "share_label", "rate_label"):
            assert part[label]["status"] == "available"
            assert part[label]["evidence_ids"]

    base_basis = facts["base_scenario_basis"]
    expected_basis = "기본 시나리오 · standard 10% / Dev·Stage EC2·DB 15%"
    assert base_basis["value"] == expected_basis
    assert base_basis["status"] == "available"
    matching_scalar_facts = [
        fact
        for fact in facts.values()
        if isinstance(fact, dict) and fact.get("value") == expected_basis
    ]
    assert matching_scalar_facts == [base_basis]
