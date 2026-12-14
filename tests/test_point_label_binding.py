from copy import deepcopy

import pytest
from reportlab.graphics.shapes import Circle, Drawing, Line, Rect, String
from reportlab.lib.colors import HexColor
from reportlab.pdfbase.pdfmetrics import stringWidth

from app.core.exceptions import AppError
from app.modules.report.flow_charts import draw
from app.modules.report.flow_horizontal_bars import draw_horizontal
from app.modules.report.flow_print_layout import (
    validate_profile,
    validate_row_cell_bindings,
)
from app.modules.report.renderer import PdfRenderer
from tests.fixtures.pdf_fonts import pdf_font_paths


def _definition(
    *,
    label_schema,
    chart_kind="interval",
    render_mode=None,
    value_label_position=None,
    row_schema_property="patternProperties",
    policy_overrides=None,
):
    row_schema = {"properties": {"display_label": label_schema}}
    row_set_schema = (
        {"patternProperties": {"^[a-z]+$": row_schema}}
        if row_schema_property == "patternProperties"
        else {"additionalProperties": row_schema}
    )
    policy = {}
    if render_mode is not None:
        policy["render_mode"] = render_mode
    if value_label_position is not None:
        policy["value_label_position"] = value_label_position
    policy.update(policy_overrides or {})
    return {
        "facts_schema": {
            "properties": {"source_rows": {"properties": {"rows": row_set_schema}}}
        },
        "authored_schema": {"properties": {}},
        "document_spec": {
            "blocks": [
                {
                    "id": "chart",
                    "kind": "chart",
                    "chart_kind": chart_kind,
                    "row_source": {"origin": "facts", "field_id": "source_rows"},
                    "point_label_field": "display_label",
                    "y_fields": ["lower", "upper", "point"]
                    if chart_kind == "interval"
                    else ["count"],
                }
            ]
        },
        "_flow_print_layout": {"charts": {"chart": policy}},
    }


def _text_fact_field():
    return {
        "type": "object",
        "properties": {"value": {"anyOf": [{"type": "string"}, {"type": "null"}]}},
    }


def test_point_label_requires_a_declared_text_row_field_and_supported_chart():
    validate_row_cell_bindings(_definition(label_schema=_text_fact_field()))
    validate_row_cell_bindings(
        _definition(
            label_schema=_text_fact_field(),
            chart_kind="inline_bars",
            render_mode="magnitude_track",
            value_label_position="bar_end",
            row_schema_property="additionalProperties",
        )
    )
    validate_row_cell_bindings(
        _definition(label_schema=_text_fact_field(), chart_kind="line")
    )
    validate_row_cell_bindings(
        _definition(
            label_schema=_text_fact_field(),
            chart_kind="interval",
            render_mode="horizontal_interval",
        )
    )
    validate_row_cell_bindings(
        _definition(
            label_schema=_text_fact_field(),
            chart_kind="bar",
            render_mode="bar",
        )
    )

    numeric_field = _text_fact_field()
    numeric_field["properties"]["value"] = {"type": "integer"}
    with pytest.raises(AppError):
        validate_row_cell_bindings(_definition(label_schema=numeric_field))

    unsupported = _definition(
        label_schema=_text_fact_field(),
        chart_kind="interval",
        value_label_position="bar_end",
    )
    with pytest.raises(AppError):
        validate_row_cell_bindings(unsupported)


def test_observation_state_requires_declared_text_metadata_on_line_charts():
    state_schema = {
        "type": "object",
        "properties": {"value": {"type": ["string", "null"]}},
    }
    definition = _definition(
        label_schema=_text_fact_field(),
        chart_kind="line",
        policy_overrides={
            "partial_observation_style": {
                "background": "#F5EDE4",
                "border_style": "dashed",
            }
        },
    )
    block = definition["document_spec"]["blocks"][0]
    block["observation_state_field"] = "observation_state"
    rows = definition["facts_schema"]["properties"]["source_rows"]["properties"]["rows"]
    rows["patternProperties"]["^[a-z]+$"]["properties"]["observation_state"] = (
        state_schema
    )

    validate_row_cell_bindings(definition)
    validate_profile(
        {
            "version": 1,
            "charts": {
                "chart": {
                    "partial_observation_style": {
                        "background": "#F5EDE4",
                        "border_style": "dashed",
                    }
                }
            },
        },
        definition["document_spec"],
    )

    numeric_state = deepcopy(definition)
    state_schema = numeric_state["facts_schema"]["properties"]["source_rows"][
        "properties"
    ]["rows"]["patternProperties"]["^[a-z]+$"]["properties"]["observation_state"]
    state_schema["properties"]["value"] = {"type": "integer"}
    with pytest.raises(AppError):
        validate_row_cell_bindings(numeric_state)

    unsupported = deepcopy(definition)
    unsupported["document_spec"]["blocks"][0]["chart_kind"] = "waterfall"
    with pytest.raises(AppError):
        validate_row_cell_bindings(unsupported)

    missing_state = deepcopy(definition["document_spec"])
    missing_state["blocks"][0].pop("observation_state_field")
    with pytest.raises(AppError):
        validate_profile(
            {
                "version": 1,
                "charts": {
                    "chart": {
                        "partial_observation_style": {
                            "background": "#F5EDE4",
                            "border_style": "dashed",
                        }
                    }
                },
            },
            missing_state,
        )


def test_observation_note_requires_text_binding_state_and_measured_style():
    state_schema = {
        "type": "object",
        "properties": {"value": {"type": ["string", "null"]}},
    }
    note_schema = deepcopy(state_schema)
    definition = _definition(
        label_schema=_text_fact_field(),
        chart_kind="line",
        policy_overrides={
            "partial_observation_style": {
                "background": "#F5EDE4",
                "border_style": "solid",
                "foreground": "#5A4636",
                "font_size_pt": 8,
            }
        },
    )
    block = definition["document_spec"]["blocks"][0]
    block["observation_state_field"] = "observation_state"
    block["observation_note_field"] = "observation_note"
    rows = definition["facts_schema"]["properties"]["source_rows"]["properties"]
    row_schema = rows["rows"]["patternProperties"]["^[a-z]+$"]["properties"]
    row_schema["observation_state"] = state_schema
    row_schema["observation_note"] = note_schema

    validate_row_cell_bindings(definition)

    invalid_note_type = deepcopy(definition)
    row_schema = invalid_note_type["facts_schema"]["properties"]["source_rows"][
        "properties"
    ]["rows"]["patternProperties"]["^[a-z]+$"]["properties"]
    row_schema["observation_note"]["properties"]["value"] = {"type": "integer"}
    with pytest.raises(AppError):
        validate_row_cell_bindings(invalid_note_type)

    missing_state = deepcopy(definition)
    del missing_state["document_spec"]["blocks"][0]["observation_state_field"]
    with pytest.raises(AppError):
        validate_row_cell_bindings(missing_state)

    unstyled_note = deepcopy(definition)
    unstyled_note["_flow_print_layout"]["charts"]["chart"][
        "partial_observation_style"
    ].pop("foreground")
    with pytest.raises(AppError):
        validate_row_cell_bindings(unstyled_note)


def test_observation_note_spans_only_its_contiguous_partial_band_and_preserves_no_note():
    PdfRenderer(*pdf_font_paths())
    block = {
        "id": "chart",
        "chart_kind": "line",
        "style": {},
        "points": [
            {
                "id": "gap-1",
                "x": "01",
                "ys": ["0"],
                "observation_state": "partial",
                "observation_note": "무로그 3일",
            },
            {
                "id": "gap-2",
                "x": "02",
                "ys": ["0"],
                "observation_state": "partial",
                "observation_note": None,
            },
            {
                "id": "gap-3",
                "x": "03",
                "ys": ["0"],
                "observation_state": "partial",
                "observation_note": None,
            },
            {
                "id": "complete",
                "x": "04",
                "ys": ["4"],
                "observation_state": "complete",
                "observation_note": None,
            },
        ],
        "series_labels": ["관측"],
        "x_label": "",
        "y_label": "",
    }
    policy = {
        "show_legend": False,
        "partial_observation_style": {
            "background": "#F5EDE4",
            "border_style": "solid",
            "foreground": "#5A4636",
            "font_size_pt": 8,
        },
    }
    with_note = draw(block, 400, policy)
    without_note = draw(
        {
            **block,
            "points": [
                {
                    key: value
                    for key, value in point.items()
                    if key != "observation_note"
                }
                for point in block["points"]
            ],
        },
        400,
        policy,
    )

    notes = [
        item
        for item in with_note.contents
        if isinstance(item, String) and item.text == "무로그 3일"
    ]
    note_bands = [
        item
        for item in with_note.contents
        if isinstance(item, Rect) and item.fillColor == HexColor("#F5EDE4")
    ]
    legacy_bands = [
        item
        for item in without_note.contents
        if isinstance(item, Rect) and item.fillColor == HexColor("#F5EDE4")
    ]
    assert len(notes) == 1 and notes[0].fontSize == 8
    assert notes[0].fillColor == HexColor("#5A4636")
    assert len(note_bands) == 1 and note_bands[0].width > legacy_bands[0].width * 2
    assert len(legacy_bands) == 3
    assert with_note.height > without_note.height
    assert not any(
        isinstance(item, Rect) and item.fillColor == HexColor("#5A4636")
        for item in with_note.contents
    )

    invalid_note_state = deepcopy(block)
    invalid_note_state["points"][0]["observation_state"] = "complete"
    with pytest.raises(AppError) as error:
        draw(invalid_note_state, 400, policy)
    assert error.value.status == 422


def test_vertical_bar_uses_explicit_text_and_null_before_numeric_fallback():
    PdfRenderer(*pdf_font_paths())
    block = {
        "chart_kind": "bar",
        "style": {},
        "x_label": "기간",
        "y_label": "관측값",
        "series_labels": ["건수"],
        "points": [
            {"id": "exact", "x": "첫째", "ys": ["1000"], "label": "1,000건"},
            {"id": "hidden", "x": "둘째", "ys": ["2000"], "label": None},
            {"id": "fallback", "x": "셋째", "ys": ["3000"]},
        ],
    }

    picture = draw(
        block,
        470,
        {
            "show_value_labels": True,
            "value_fixed_decimals": 0,
            "palette": ["#276C9F"],
            "show_legend": False,
        },
    )

    labels = {
        item.text: item
        for item in picture.contents
        if isinstance(item, String) and item.text in {"1,000건", "3,000"}
    }
    assert set(labels) == {"1,000건", "3,000"}
    assert labels["1,000건"].fillColor == HexColor("#276C9F")
    explicit_box = labels["1,000건"].getBounds()
    bars = [
        item
        for item in picture.contents
        if isinstance(item, Rect) and item.fillColor == HexColor("#276C9F")
    ]
    assert bars
    assert all(
        explicit_box[2] <= bar.x
        or explicit_box[0] >= bar.x + bar.width
        or explicit_box[3] <= bar.y
        or explicit_box[1] >= bar.y + bar.height
        for bar in bars
    )


def test_horizontal_bar_uses_exact_labels_at_each_measured_bar_end():
    PdfRenderer(*pdf_font_paths())
    block = {
        "chart_kind": "inline_bars",
        "x_label": "우선순위",
        "y_label": "선정 학습자",
        "series_labels": ["학습자 수"],
        "points": [
            {"id": "p1", "x": "P1", "ys": ["315"], "label": "315명 (14.2%)"},
            {
                "id": "p2",
                "x": "P2",
                "ys": ["140"],
                "label": "140명 (6.3%) — 우선순위별 대상 학습자",
            },
            {"id": "p3", "x": "P3", "ys": ["0"], "label": "0명 (0.0%)"},
            {"id": "p4", "x": "P4", "ys": [None], "label": None},
        ],
    }
    original = deepcopy(block)
    policy = {
        "render_mode": "magnitude_track",
        "height_pt": 114.9,
        "bar_height_pt": 19.6,
        "row_min_height_pt": 36.4,
        "value_label_position": "bar_end",
        "value_suffix": "%",
        "plot_margins_pt": {"left": 62, "right": 84, "top": 11.1, "bottom": 11.4},
        "track_color": "#FFFFFF",
        "palette": ["#12847A"],
        "point_colors": {"p1": "#12847A", "p2": "#38748C", "p3": "#A4B8C3"},
        "label_style": {"font_size_pt": 9.5},
        "value_style": {"font_size_pt": 10.2},
    }

    picture = draw_horizontal(block, 482, policy)

    assert isinstance(picture, Drawing)
    assert block == original
    labels = {
        item.text: item
        for item in picture.contents
        if isinstance(item, String)
        and item.text
        in {
            "315명 (14.2%)",
            "140명 (6.3%) — 우선순위별 대상 학습자",
            "0명 (0.0%)",
        }
    }
    bars = {
        item.fillColor: item
        for item in picture.contents
        if isinstance(item, Rect)
        and item.fillColor in {HexColor("#12847A"), HexColor("#38748C")}
    }
    assert set(labels) == {
        "315명 (14.2%)",
        "140명 (6.3%) — 우선순위별 대상 학습자",
        "0명 (0.0%)",
    }
    for label, color in (
        ("315명 (14.2%)", HexColor("#12847A")),
        ("140명 (6.3%) — 우선순위별 대상 학습자", HexColor("#38748C")),
    ):
        bar = bars[color]
        end = bar.x + bar.width
        text = labels[label]
        assert text.textAnchor == "start"
        assert text.x == pytest.approx(end + 8)
        assert (
            text.x + stringWidth(text.text, text.fontName, text.fontSize)
            <= picture.width
        )
    assert all(
        item.text != "0" for item in picture.contents if isinstance(item, String)
    )
    assert all(
        item.text != "미관측" for item in picture.contents if isinstance(item, String)
    )


def test_vertical_interval_displays_declared_marker_labels_in_front_with_checked_y_axis():
    PdfRenderer(*pdf_font_paths())
    block = {
        "chart_kind": "interval",
        "style": {},
        "x_label": "관측 기준일",
        "y_label": "7일 재개율 (%)",
        "series_labels": ["관측값"],
        "points": [
            {
                "id": "jan",
                "x": "01/10",
                "ys": ["2.5", "7.2", "4.1"],
                "label": "4.1% (7/170)",
            },
            {
                "id": "feb",
                "x": "02/10",
                "ys": ["3.0", "8.0", "5.2"],
                "label": "5.2% (9/173)",
            },
        ],
    }
    policy = {
        "axis_contract": {"y": {}},
        "y_reference_lines": [{"value": 4, "label": "4% 계획 기준"}],
        "show_legend": False,
        "show_x_label": False,
        "plot_margins_pt": {"left": 45, "right": 15, "top": 10, "bottom": 26},
        "value_style": {"font_size_pt": 9.3, "foreground": "#138479", "bold": True},
    }

    picture = draw(block, 470, policy)

    assert isinstance(picture, Drawing)
    labels = [
        item
        for item in picture.contents
        if isinstance(item, String) and item.text in {"4.1% (7/170)", "5.2% (9/173)"}
    ]
    markers = [item for item in picture.contents if isinstance(item, Circle)]
    assert len(labels) == 2 and len(markers) == 2
    assert [item.text for item in picture.contents[-2:]] == [
        "4.1% (7/170)",
        "5.2% (9/173)",
    ]
    assert all(item.fillColor == HexColor("#138479") for item in labels)
    assert all(
        item.x - stringWidth(item.text, item.fontName, item.fontSize) / 2 > 0
        for item in labels
    )


def test_horizontal_interval_prefers_explicit_labels_and_keeps_missing_medians_missing():
    PdfRenderer(*pdf_font_paths())
    block = {
        "chart_kind": "interval",
        "style": {},
        "x_label": "구역",
        "y_label": "체류 시간 (분)",
        "series_labels": ["분포"],
        "points": [
            {"id": "shown", "x": "A 구역", "ys": ["1", "8", "4"], "label": "5% (1/20)"},
            {"id": "hidden", "x": "B 구역", "ys": ["2", "9", "6"], "label": None},
            {
                "id": "without_median",
                "x": "C 구역",
                "ys": ["3", "10", None],
                "label": "9% (2/20)",
            },
        ],
    }
    original = deepcopy(block)
    picture = draw(
        block,
        470,
        {
            "render_mode": "horizontal_interval",
            "show_value_labels": True,
            "value_fixed_decimals": 1,
            "palette": ["#007F83"],
        },
    )

    assert isinstance(picture, Drawing)
    assert block == original
    labels = [
        item
        for item in picture.contents
        if isinstance(item, String) and item.text in {"5% (1/20)", "9% (2/20)"}
    ]
    assert [item.text for item in labels] == ["5% (1/20)", "9% (2/20)"]
    assert all(item.fillColor == HexColor("#007F83") for item in labels)
    assert all(
        item.getBounds()[0] >= 0 and item.getBounds()[2] <= picture.width
        for item in labels
    )
    assert all(
        item.text not in {"+4.0", "+6.0", "+0.0"}
        for item in picture.contents
        if isinstance(item, String)
    )
    assert all(not isinstance(item, Rect) for item in picture.contents)


def test_horizontal_interval_supports_top_ticks_references_heading_and_hidden_caps():
    PdfRenderer(*pdf_font_paths())
    policy = {
        "render_mode": "horizontal_interval",
        "x_tick_position": "top",
        "x_reference_lines": [
            {
                "value": 5,
                "label": "5분 기준",
                "style": {
                    "foreground": "#C46B2D",
                    "border_width_pt": 1.2,
                    "border_style": "dashed",
                },
            }
        ],
        "axis_contract": {"x": {"bounds": [0, None], "target_intervals": 6}},
        "point_label_heading": "5분 이상 비율",
        "axis_title_style": {"font_size_pt": 9},
        "interval_cap_half_height_pt": 0,
        "palette": ["#12847A", "#263A52"],
        "plot_margins_pt": {
            "left": 90,
            "right": 110,
            "top": 15,
            "bottom": 0,
        },
    }
    definition = _definition(
        label_schema=_text_fact_field(),
        render_mode="horizontal_interval",
        policy_overrides=policy,
    )
    validate_profile(
        {"version": 1, "charts": {"chart": policy}},
        definition["document_spec"],
    )
    block = {
        "chart_kind": "interval",
        "style": {},
        "x_label": "관측 지점",
        "y_label": "",
        "series_labels": ["분포"],
        "points": [
            {"id": "a", "x": "A", "ys": ["1", "4", "2.5"], "label": "2.5분"},
            {"id": "b", "x": "B", "ys": ["2", "4.5", "3"], "label": "3분"},
        ],
    }

    picture = draw(block, 470, policy)

    assert isinstance(picture, Drawing)
    texts = [item for item in picture.contents if isinstance(item, String)]
    heading = next(item for item in texts if item.text == "5분 이상 비율")
    threshold = next(item for item in texts if item.text == "5분 기준")
    explicit_labels = [item for item in texts if item.text in {"2.5분", "3분"}]
    orange_reference = [
        item
        for item in picture.contents
        if isinstance(item, Line)
        and item.x1 == pytest.approx(item.x2)
        and item.strokeColor == HexColor("#C46B2D")
    ]
    intervals = [
        item
        for item in picture.contents
        if isinstance(item, Line)
        and item.y1 == pytest.approx(item.y2)
        and item.strokeColor == HexColor("#12847A")
    ]
    markers = [item for item in picture.contents if isinstance(item, Circle)]
    tick_labels = [item for item in texts if item.text.replace(".", "", 1).isdigit()]

    assert len(orange_reference) == 1
    assert orange_reference[0].strokeDashArray == [3, 2]
    assert len(intervals) == 2
    assert len(markers) == 2
    assert all(item.fillColor == HexColor("#263A52") for item in markers)
    assert len(explicit_labels) == 2
    assert all(item.y > intervals[0].y1 for item in tick_labels)
    assert heading.getBounds()[0] >= intervals[0].x2
    assert threshold.y > intervals[0].y1
    assert all(
        not (
            isinstance(item, Line)
            and item.strokeColor == HexColor("#12847A")
            and item.x1 == pytest.approx(item.x2)
        )
        for item in picture.contents
    )


def test_horizontal_interval_rejects_axis_options_on_other_chart_modes():
    definition = _definition(
        label_schema=_text_fact_field(),
        chart_kind="line",
        policy_overrides={"x_tick_position": "top"},
    )

    with pytest.raises(AppError):
        validate_profile(
            {
                "version": 1,
                "charts": {
                    "chart": definition["_flow_print_layout"]["charts"]["chart"]
                },
            },
            definition["document_spec"],
        )


def test_line_uses_explicit_labels_and_keeps_legacy_numeric_fallback():
    PdfRenderer(*pdf_font_paths())
    block = {
        "chart_kind": "line",
        "style": {},
        "x_label": "기간",
        "y_label": "성과 (초)",
        "series_labels": ["P95"],
        "points": [
            {"id": "peak", "x": "1월", "ys": ["7.55"], "label": "7.55초"},
            {"id": "selected-off", "x": "2월", "ys": ["6.8"], "label": None},
            {"id": "legacy", "x": "3월", "ys": ["6.2"]},
        ],
    }
    policy = {
        "show_legend": False,
        "show_value_labels": True,
        "axis_contract": {"y": {}},
        "value_fixed_decimals": 2,
        "value_style": {"font_size_pt": 9, "foreground": "#138479"},
    }

    picture = draw(block, 470, policy)

    labels = [
        item.text
        for item in picture.contents
        if isinstance(item, String) and item.text in {"7.55초", "6.80", "6.20"}
    ]
    assert "7.55초" in labels
    assert "6.20" in labels
    assert "6.80" not in labels
