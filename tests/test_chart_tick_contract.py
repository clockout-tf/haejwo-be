"""Source chart tick styles stay separate from editable body styles."""

import pytest

from app.core.contracts import SCHEMAS, validate
from app.core.exceptions import AppError
from app.modules.report.flow_print_layout import validate_profile


def profile(style):
    return {"version": 1, "charts": {"chart": {"y_tick_style": style}}}


def specification(kind="bar"):
    return {
        "blocks": [
            {
                "id": "chart",
                "kind": "chart",
                "chart_kind": kind,
                "y_fields": ["low", "high", "median"]
                if kind == "interval"
                else ["value"],
                "series_field": None,
            }
        ]
    }


def test_원본_7점7_눈금과_사용자_본문_8포인트_제한을_구별한다():
    validate_profile(profile({"font_size_pt": 7.7}), specification())
    with pytest.raises(AppError):
        validate(SCHEMAS["Style"], {"font_size_pt": 7.7})


@pytest.mark.parametrize(
    "style",
    [
        {"font_size_pt": 0},
        {"font_size_pt": -1},
        {"padding_pt": 8},
    ],
)
def test_숫자_눈금에_잘못된_크기나_미지원_속성을_허용하지_않는다(style):
    with pytest.raises(AppError):
        validate_profile(profile(style), specification())


def test_원형_차트에_숫자_Y축_속성을_지정하면_거절한다():
    with pytest.raises(AppError):
        validate_profile(profile({"font_size_pt": 7.7}), specification("composition"))


def test_chart_visual_options_are_limited_to_supported_modes():
    validate_profile(
        {
            "version": 1,
            "charts": {
                "chart": {
                    "plot_margins_pt": {
                        "left": 36,
                        "right": 7.2,
                        "top": 6.8,
                        "bottom": 33.6,
                    },
                    "y_label_position": "left-vertical",
                    "show_size_note": False,
                    "size_label": "시작 수",
                    "x_value_suffix": "%p",
                }
            },
        },
        specification("bubble"),
    )
    for kind in ("bar", "stacked_bar"):
        validate_profile(
            {
                "version": 1,
                "charts": {"chart": {"x_tick_style": {"font_size_pt": 7}}},
            },
            specification(kind),
        )
    with pytest.raises(AppError):
        validate_profile(
            {"version": 1, "charts": {"chart": {"x_tick_style": {"font_size_pt": 7}}}},
            specification("composition"),
        )
    with pytest.raises(AppError):
        validate_profile(
            {
                "version": 1,
                "charts": {
                    "chart": {
                        "show_size_note": False,
                    }
                },
            },
            specification("bubble"),
        )


@pytest.mark.parametrize("kind", ["line", "bar", "interval"])
def test_cartesian_axis_title_style_and_vertical_y_title_are_supported(kind):
    policy = {
        "axis_title_style": {"font_size_pt": 9.3, "foreground": "#476E99"},
        "y_label_position": "left-vertical",
        "y_label_offset_pt": 24,
    }
    validate_profile({"version": 1, "charts": {"chart": policy}}, specification(kind))

    for unsupported_kind in ("composition", "heatmap"):
        with pytest.raises(AppError):
            validate_profile(
                {"version": 1, "charts": {"chart": policy}},
                specification(unsupported_kind),
            )


def test_left_header_text_is_limited_to_page_start_rows_and_breaks():
    blocks = [
        {"id": "body", "kind": "fixed"},
        {"id": "next", "kind": "fixed"},
    ]
    first_row = {"regions": [{"width_pct": 100, "block_ids": ["body"]}]}
    header_row = {
        "regions": [{"width_pct": 100, "block_ids": ["next"]}],
        "header_left_text": "METRIC GUIDE",
    }

    validate_profile(
        {"version": 1, "rows": [header_row]},
        {"blocks": blocks},
    )
    validate_profile(
        {
            "version": 1,
            "rows": [
                first_row,
                {**header_row, "page_break_before": True},
            ],
        },
        {"blocks": blocks},
    )
    with pytest.raises(AppError):
        validate_profile(
            {"version": 1, "rows": [first_row, header_row]},
            {"blocks": blocks},
        )


def test_calendar_presentation_supports_bars_but_calendar_day_ticks_remain_line_only():
    policy = {
        "x_tick_style": {"font_size_pt": 7, "foreground": "#536C7C"},
        "x_date_presentation": "month_day_slash",
        "x_tick_calendar_days": 5,
    }
    validate_profile(
        {"version": 1, "charts": {"chart": policy}},
        specification("line"),
    )

    with pytest.raises(AppError):
        validate_profile(
            {
                "version": 1,
                "charts": {
                    "chart": {
                        "x_date_presentation": "day_of_month_padded",
                        "x_tick_calendar_days": 5,
                    }
                },
            },
            specification("bar"),
        )
    validate_profile(
        {
            "version": 1,
            "charts": {
                "chart": {
                    "x_date_presentation": "day_of_month_padded",
                    "x_tick_stride": 5,
                }
            },
        },
        specification("bar"),
    )
    with pytest.raises(AppError):
        validate_profile(
            {
                "version": 1,
                "charts": {"chart": {"x_tick_calendar_days": 5}},
            },
            specification("line"),
        )


def test_x_axis_title_visibility_is_a_boolean_line_or_bar_option():
    validate_profile(
        {"version": 1, "charts": {"chart": {"show_x_label": False}}},
        specification("line"),
    )
    validate_profile(
        {"version": 1, "charts": {"chart": {"show_x_label": False}}},
        specification("bar"),
    )

    with pytest.raises(AppError):
        validate_profile(
            {"version": 1, "charts": {"chart": {"show_x_label": False}}},
            specification("composition"),
        )
    with pytest.raises(AppError):
        validate_profile(
            {"version": 1, "charts": {"chart": {"show_x_label": "false"}}},
            specification("line"),
        )


def test_explicit_x_value_suffix_is_supported_for_bar_categories_only():
    profile = {"version": 1, "charts": {"chart": {"x_value_suffix": "시"}}}
    validate_profile(profile, specification("bar"))

    with pytest.raises(AppError):
        validate_profile(profile, specification("line"))


@pytest.mark.parametrize(
    ("field", "minimum", "maximum"),
    [
        ("bar_height_pt", 1, 96),
        ("row_min_height_pt", 1, 256),
    ],
)
def test_horizontal_bar_geometry_fields_are_limited_to_supported_render_modes(
    field, minimum, maximum
):
    for render_mode in ("horizontal_bar", "magnitude_track"):
        for value in (minimum, maximum):
            validate_profile(
                {
                    "version": 1,
                    "charts": {
                        "chart": {
                            "render_mode": render_mode,
                            field: value,
                            "plot_margins_pt": {
                                "left": 30,
                                "right": 12,
                                "top": 10,
                                "bottom": 10,
                            },
                        }
                    },
                },
                specification("bar"),
            )

    for render_mode in ("bar", "line"):
        with pytest.raises(AppError):
            validate_profile(
                {
                    "version": 1,
                    "charts": {"chart": {"render_mode": render_mode, field: minimum}},
                },
                specification("bar"),
            )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("bar_height_pt", True),
        ("bar_height_pt", False),
        ("row_min_height_pt", True),
        ("row_min_height_pt", False),
    ],
)
def test_horizontal_bar_geometry_fields_reject_boolean_numbers(field, value):
    with pytest.raises(AppError):
        validate_profile(
            {
                "version": 1,
                "charts": {"chart": {"render_mode": "horizontal_bar", field: value}},
            },
            specification("bar"),
        )


def test_explicit_bar_width_ratio_is_valid_only_for_vertical_bar_charts():
    for value in (0.01, 1):
        validate_profile(
            {
                "version": 1,
                "charts": {
                    "chart": {
                        "bar_width_ratio": value,
                        "plot_margins_pt": {
                            "left": 36,
                            "right": 12,
                            "top": 9,
                            "bottom": 20,
                        },
                    }
                },
            },
            specification("bar"),
        )

    for render_mode in ("line", "horizontal_bar", "magnitude_track"):
        with pytest.raises(AppError):
            validate_profile(
                {
                    "version": 1,
                    "charts": {
                        "chart": {
                            "render_mode": render_mode,
                            "bar_width_ratio": 0.62,
                        }
                    },
                },
                specification("bar"),
            )

    for value in (True, False, 0, 1.01):
        with pytest.raises(AppError):
            validate_profile(
                {
                    "version": 1,
                    "charts": {"chart": {"bar_width_ratio": value}},
                },
                specification("bar"),
            )


def test_line_point_inset_is_opt_in_and_limited_to_line_charts():
    profile = {
        "version": 1,
        "charts": {
            "chart": {
                "plot_margins_pt": {
                    "left": 30,
                    "right": 5,
                    "top": 14,
                    "bottom": 32,
                },
                "line_point_inset_pt": 3,
            }
        },
    }
    validate_profile(profile, specification("line"))

    with pytest.raises(AppError):
        validate_profile(profile, specification("bar"))
    with pytest.raises(AppError):
        validate_profile(
            {
                "version": 1,
                "charts": {"chart": {"line_point_inset_pt": 101}},
            },
            specification("line"),
        )


@pytest.mark.parametrize(
    "field", ["caption_inset_pt", "caption_top_pt", "caption_bottom_pt"]
)
def test_chart_caption_spacing_options_have_explicit_pt_bounds(field):
    for value in (0, 48):
        validate_profile(
            {"version": 1, "charts": {"chart": {field: value}}},
            specification("line"),
        )

    for value in (True, False, -0.01, 48.01, float("nan"), float("inf")):
        with pytest.raises(AppError):
            validate_profile(
                {"version": 1, "charts": {"chart": {field: value}}},
                specification("line"),
            )


@pytest.mark.parametrize(
    "style",
    [
        {"border_style": "none"},
        {"border_color": "#123456"},
        {"font_size_pt": 9},
    ],
)
def test_interval_zero_reference_style_rejects_unsupported_fields(style):
    with pytest.raises(AppError):
        validate_profile(
            {
                "version": 1,
                "charts": {
                    "chart": {
                        "render_mode": "horizontal_interval",
                        "zero_reference_style": style,
                    }
                },
            },
            specification("interval"),
        )


def test_interval_accepts_only_the_contract_zero_reference_style_fields():
    validate_profile(
        {
            "version": 1,
            "charts": {
                "chart": {
                    "render_mode": "horizontal_interval",
                    "zero_reference_style": {
                        "foreground": "#74818B",
                        "border_width_pt": 0.9,
                        "border_style": "solid",
                    },
                }
            },
        },
        specification("interval"),
    )
