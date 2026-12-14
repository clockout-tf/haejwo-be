"""Plot width changes geometry while preserving heading width and font size."""

import pytest
from reportlab.graphics.shapes import Drawing, Group, String

from app.core.exceptions import AppError
from app.modules.report.flow_charts import draw
from app.modules.report.renderer import PdfRenderer
from tests.fixtures.pdf_fonts import pdf_font_paths


@pytest.fixture
def chart():
    PdfRenderer(*pdf_font_paths())
    return {
        "id": "demand",
        "chart_kind": "interval",
        "style": {},
        "points": [
            {
                "id": "a",
                "x": "학습 분야",
                "ys": ["-1", "2", "0.5"],
                "size": None,
                "series": None,
            },
        ],
        "x_label": "",
        "y_label": "%p",
        "series_labels": [],
    }


def text_styles(drawing):
    values = []
    for node in drawing.contents:
        if isinstance(node, (Drawing, Group)):
            values.extend(text_styles(node))
        elif isinstance(node, String):
            values.append((node.text, node.fontName, node.fontSize))
    return values


def test_plot_width_centers_geometry_without_scaling_or_narrowing_heading(chart):
    policy = {
        "render_mode": "horizontal_interval",
        "height_pt": 215.75,
        "inner_title": "제목",
        "inner_title_style": {"font_size_pt": 13},
    }
    before = draw(chart, 493.104, policy)
    after = draw(chart, 493.104, {**policy, "plot_width_pct": 476.2 / 493.104 * 100})
    assert after.width == before.width == 493.104
    assert after.height == before.height
    assert text_styles(after) == text_styles(before)
    centered = after.contents[0]
    group = centered.contents[0]
    assert group.transform[4] == pytest.approx(8.452)
    assert group.contents[0].width == pytest.approx(476.2)


@pytest.mark.parametrize("percentage", [0, -1, 101, float("nan")])
def test_invalid_plot_percentage_fails_instead_of_silently_scaling(chart, percentage):
    with pytest.raises(AppError):
        draw(chart, 493.104, {"plot_width_pct": percentage})


def test_narrow_available_plot_fails_with_original_font_sizes(chart):
    with pytest.raises(AppError):
        draw(chart, 493.104, {"plot_width_pct": 1})
