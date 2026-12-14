"""Zero-count composition keeps its legend without reserving a blank bar."""

from xml.etree import ElementTree

import pytest
from reportlab.graphics.shapes import Rect, String

from app.modules.report.chart_svg import drawing_to_svg
from app.modules.report.flow_charts import draw
from app.modules.report.renderer import PdfRenderer
from tests.fixtures.pdf_fonts import pdf_font_paths


@pytest.fixture
def chart_and_policy():
    PdfRenderer(*pdf_font_paths())
    block = {
        "id": "progress",
        "kind": "chart",
        "chart_kind": "composition",
        "style": {},
        "points": [
            {"id": f"range-{index}", "x": label, "ys": ["0"]}
            for index, label in enumerate(
                ("0~20% 미만", "20~50% 미만", "50~80% 미만", "80% 이상")
            )
        ],
        "series_labels": [],
        "x_label": "",
        "y_label": "",
    }
    policy = {
        "height_pt": 53.3,
        "render_mode": "composition_bar",
        "show_legend": True,
        "legend_detail": "overflow",
        "value_suffix": "건",
        "label_style": {"text_align": "center", "font_size_pt": 9.5},
        "value_style": {"min_row_height_pt": 18},
    }
    return block, policy


def test_zero_counts_keep_legend_and_svg_geometry_without_blank_bar(chart_and_policy):
    block, policy = chart_and_policy
    zero = draw(block, 493.104, policy)
    labels = [item.text for item in zero.contents if isinstance(item, String)]
    assert len([item for item in labels if item == "0건 · 비율 미관측"]) == 4
    assert all(point["x"] in labels for point in block["points"])
    assert len([item for item in zero.contents if isinstance(item, Rect)]) == 4
    assert zero.height < policy["height_pt"]

    svg = ElementTree.fromstring(drawing_to_svg(zero, pdf_font_paths()))
    assert float(svg.attrib["height"]) == pytest.approx(zero.height)
    assert float(svg.attrib["width"]) == pytest.approx(zero.width)
    title = svg.find("{http://www.w3.org/2000/svg}title")
    assert title is not None and title.text.count("0건 · 비율 미관측") == 4


def test_nonzero_and_unobserved_cases_keep_existing_height(chart_and_policy):
    block, policy = chart_and_policy
    zero = draw(block, 493.104, policy)
    block["points"][0]["ys"] = ["1"]
    positive = draw(block, 493.104, policy)
    assert positive.height == pytest.approx(zero.height + policy["height_pt"])
    segments = [item for item in positive.contents if isinstance(item, Rect)]
    assert len(segments) == 5
    assert segments[0].width == pytest.approx(493.104 - 16)

    for point in block["points"]:
        point["ys"] = [None]
    unobserved = draw(block, 493.104, policy)
    assert unobserved.height == pytest.approx(zero.height + policy["height_pt"])
