"""Exercise the shared vector output with actual Noto glyphs, not fallback fonts."""

from copy import deepcopy
from xml.etree import ElementTree as ET

import pytest
from reportlab.graphics.shapes import Drawing, String
from reportlab.lib.pagesizes import A4
from reportlab.platypus import Paragraph, Spacer

from app.core.exceptions import AppError
from app.modules.report.chart_svg import drawing_to_svg
from app.modules.report.flow_chart_projection import attach_chart_svgs
from app.modules.report.flow_pdf import _region_row
from app.modules.report.flow_pdf_regions import ParallelRegions
from app.modules.report.renderer import PdfRenderer
from tests.fixtures.pdf_fonts import pdf_font_paths

SVG = "{http://www.w3.org/2000/svg}"


def drawing(text="한글 관측 1.3", font="NotoSansKR"):
    picture = Drawing(400.25, 155.75)
    picture.add(String(10.5, 22.125, text, fontName=font, fontSize=9))
    return picture


def test_svg_outlines_actual_noto_and_preserves_fractional_coordinates():
    fonts = pdf_font_paths()
    PdfRenderer(*fonts)
    picture = drawing()
    source = deepcopy([shape.getProperties() for shape in picture.contents])
    content = drawing_to_svg(picture, fonts)
    root = ET.fromstring(content)
    assert root.get("viewBox") == "0 0 400.25 155.75"
    assert root.find(SVG + "title").text == "한글 관측 1.3"
    assert len(root.findall(".//" + SVG + "path")) > 1
    assert not root.findall(".//" + SVG + "text")
    assert "translate(0,44.25)" in content
    assert "<!DOCTYPE" not in content and "<script" not in content
    assert [shape.getProperties() for shape in picture.contents] == source


def test_svg_label_markup_remains_literal_and_every_reference_is_internal():
    fonts = pdf_font_paths()
    PdfRenderer(*fonts)
    label = '<script>alert("x")</script> & 한글'
    root = ET.fromstring(drawing_to_svg(drawing(label), fonts))
    assert root.find(SVG + "title").text == label
    assert not root.findall(".//" + SVG + "script")
    assert all(
        node.get("href").startswith("#")
        for node in root.iter()
        if "href" in node.attrib
    )


def test_svg_rejects_missing_glyph_instead_of_using_an_uncontrolled_font():
    fonts = pdf_font_paths()
    PdfRenderer(*fonts)
    with pytest.raises(AppError) as error:
        drawing_to_svg(drawing("한글 \U0010ffff"), fonts)
    assert error.value.status == 422


def test_svg_uses_both_registered_noto_faces_without_external_font_resources():
    fonts = pdf_font_paths()
    PdfRenderer(*fonts)
    picture = drawing("한글 보통")
    picture.add(String(10, 50, "한글 굵게", fontName="NotoSansKRBold", fontSize=11))
    content = drawing_to_svg(picture, fonts)
    assert "한글 굵게" in content and "한글 보통" in content
    assert "@font-face" not in content
    assert "data:font" not in content


def _bound_chart(chart_kind="bar"):
    return {
        "id": "chart",
        "kind": "chart",
        "visibility_group": "visible",
        "title": "월간 이용",
        "text": "",
        "editable": False,
        "style": {},
        "columns": [],
        "row_ids": [],
        "cells": [],
        "points": [{"id": "p1", "x": "1월", "ys": ["4"], "size": None, "series": None}],
        "children": [],
        "asset_key": None,
        "evidence_ids": [],
        "edit_target": None,
        "level": None,
        "chart_kind": chart_kind,
        "x_label": "기간",
        "y_label": "건수",
        "series_labels": ["관측값"],
        "repeat_header": False,
        "required_display": True,
        "asset_width_pct": None,
        "empty_policy": "hide",
    }


def _document(blocks, regions=None):
    return {
        "document_digest": "a" * 64,
        "page": {"size": "A4", "orientation": "portrait", "margin_pt": 36},
        "blocks": blocks,
        "print_layout": {"rows": [{"regions": regions}]} if regions else {},
    }


def test_repeat_chart_svg_uses_each_parent_region_width_and_card_padding():
    fonts = pdf_font_paths()
    PdfRenderer(*fonts)
    items = []
    charts = []
    for parent in ("first", "second"):
        children = []
        for side in ("left", "right"):
            child = _bound_chart()
            child.update(id=f"{parent}-{side}", source_block_id=side)
            children.append(child)
            charts.append(child)
        items.append({"id": parent, "blocks": children})
    repeat = {"id": "reviews", "kind": "repeat", "repeat_items": items}
    document = _document(
        [repeat], [{"width_pct": 100, "block_ids": ["reviews"], "padding_pt": 4}]
    )
    document["print_layout"]["repeat_styles"] = {
        "reviews": {
            "padding_pt": 6,
            "rows": [
                {
                    "gap_pt": 14,
                    "regions": [
                        {"width_pct": 50, "block_ids": ["left"], "padding_pt": 2},
                        {"width_pct": 50, "block_ids": ["right"], "padding_pt": 2},
                    ],
                }
            ],
        }
    }
    attach_chart_svgs(document, fonts)
    expected_width = (A4[0] - 72 - 8 - 12 - 14) / 2 - 4
    for chart in charts:
        svg = ET.fromstring(chart["chart_svg"])
        assert float(svg.get("viewBox").split()[2]) == pytest.approx(expected_width)
    assert document["document_digest"] == "a" * 64


def test_projection_matches_visible_region_width_and_preserves_document_digest():
    fonts = pdf_font_paths()
    PdfRenderer(*fonts)
    chart = _bound_chart()
    note = {"id": "note", "kind": "fixed", "visibility_group": "visible"}
    document = _document(
        [chart, note],
        [
            {"block_ids": ["chart"], "width_pct": 60, "padding_pt": 8},
            {"block_ids": ["note"], "width_pct": 40},
        ],
    )

    result = attach_chart_svgs(document, fonts)

    expected_width = (A4[0] - 72) * 0.6 - 16
    svg = ET.fromstring(result["blocks"][0]["chart_svg"])
    assert float(svg.get("viewBox").split()[2]) == pytest.approx(expected_width)
    assert result["document_digest"] == "a" * 64


def test_projection_renormalizes_after_hidden_region_and_skips_inline_bars():
    fonts = pdf_font_paths()
    PdfRenderer(*fonts)
    chart = _bound_chart()
    document = _document(
        [chart],
        [
            {"block_ids": ["chart"], "width_pct": 60, "padding_pt": 4},
            {"block_ids": ["hidden-note"], "width_pct": 40},
        ],
    )

    attach_chart_svgs(document, fonts)

    view_box = ET.fromstring(chart["chart_svg"]).get("viewBox").split()
    assert float(view_box[2]) == pytest.approx(A4[0] - 72 - 8)
    inline = _bound_chart("inline_bars")
    attach_chart_svgs(_document([inline]), fonts)
    assert "chart_svg" not in inline


def test_stacked_region_frames_preserve_svg_pdf_width_and_skip_hidden_child_gap():
    fonts = pdf_font_paths()
    renderer = PdfRenderer(*fonts)
    charts = [_bound_chart() for _ in range(3)]
    chart_ids = ["team-chart", "environment-chart", "service-chart"]
    for chart, chart_id in zip(charts, chart_ids, strict=True):
        chart["id"] = chart_id
        chart["title"] = ""

    row = {
        "gap_pt": 13,
        "regions": [
            {"block_ids": ["team-chart"], "width_pct": 50},
            {
                "block_ids": ["environment-chart", "service-chart"],
                "width_pct": 50,
                "padding_pt": 4,
                "stack_gap_pt": 9,
                "stack_regions": [
                    {
                        "block_ids": ["environment-chart"],
                        "label": "환경 지표",
                        "band": True,
                        "label_style": {"font_size_pt": 8.5},
                        "padding_pt": 3,
                        "background": "#FFFFFF",
                        "border_color": "#DCE5ED",
                        "border_width_pt": 0.6,
                        "corner_radius_pt": 6,
                        "min_height_pt": 80,
                    },
                    {
                        "block_ids": ["service-chart"],
                        "padding_pt": 2,
                        "padding_x_pt": 5,
                        "background": "#FFFFFF",
                        "border_color": "#DCE5ED",
                        "border_width_pt": 0.6,
                        "corner_radius_pt": 6,
                        "min_height_pt": 55,
                    },
                ],
            },
        ],
    }
    document = _document(charts, row["regions"])
    document["print_layout"]["rows"] = [row]
    attach_chart_svgs(document, fonts)

    rendered_row = next(
        _region_row(
            renderer,
            {chart["id"]: chart for chart in charts},
            A4[0] - 72,
            document["print_layout"],
            row,
        )
    )
    assert isinstance(rendered_row, ParallelRegions)
    parent_region = rendered_row.regions[1]
    child_frames = [
        item for item in parent_region.content if isinstance(item, ParallelRegions)
    ]
    assert len(child_frames) == 2
    assert any(
        isinstance(item, Spacer) and item.height == 9 for item in parent_region.content
    )

    chart_by_id = {chart["id"]: chart for chart in charts}
    for index, (frame, chart_id) in enumerate(
        zip(child_frames, ["environment-chart", "service-chart"], strict=True)
    ):
        child_region = frame.regions[0]
        drawing = next(
            item for item in child_region.content if isinstance(item, Drawing)
        )
        svg_width = float(
            ET.fromstring(chart_by_id[chart_id]["chart_svg"]).get("viewBox").split()[2]
        )
        assert drawing.width == pytest.approx(svg_width)
        assert drawing.width == pytest.approx(child_region.content_width)
        assert child_region.background == "#FFFFFF"
        assert child_region.border_color == "#DCE5ED"
        if index == 0:
            assert isinstance(child_region.content[0], Paragraph)
            assert child_region.content[0].getPlainText() == "환경 지표"

    visible_blocks = {"team-chart": charts[0], "environment-chart": charts[1]}
    partial_row = next(
        _region_row(
            renderer,
            visible_blocks,
            A4[0] - 72,
            document["print_layout"],
            row,
        )
    )
    visible_child_content = partial_row.regions[1].content
    assert sum(isinstance(item, ParallelRegions) for item in visible_child_content) == 1
    assert not any(isinstance(item, Spacer) for item in visible_child_content)


@pytest.mark.parametrize("mode", ["horizontal_bar", "magnitude_track"])
def test_projection_renders_source_inline_bars_as_shared_svg(mode):
    fonts = pdf_font_paths()
    PdfRenderer(*fonts)
    chart = _bound_chart("inline_bars")
    document = _document([chart])
    document["print_layout"]["charts"] = {"chart": {"render_mode": mode}}
    before = deepcopy(chart["points"])
    attach_chart_svgs(document, fonts)
    svg = ET.fromstring(chart["chart_svg"])
    assert svg.findall(".//" + SVG + "path")
    assert not svg.findall(".//" + SVG + "text")
    assert chart["points"] == before
    assert document["document_digest"] == "a" * 64


def test_projection_renders_labeled_compact_inline_bars_as_shared_svg():
    fonts = pdf_font_paths()
    PdfRenderer(*fonts)
    chart = _bound_chart("inline_bars")
    chart["points"] = [
        {
            "id": "basic",
            "x": "기본",
            "ys": ["5978.35358", "1927.31082"],
            "size": None,
            "series": "10% / 15%",
            "label": "7,905.66",
            "secondary_label": "5.87%",
        }
    ]
    chart["series_labels"] = ["standard", "Dev·Stage EC2·DB"]
    document = _document([chart])
    document["print_layout"]["charts"] = {
        "chart": {"height_pt": 36, "show_legend": True}
    }
    before = deepcopy(chart["points"])

    attach_chart_svgs(document, fonts)

    svg = ET.fromstring(chart["chart_svg"])
    assert svg.get("viewBox", "").startswith("0 0 ")
    assert svg.findall(".//" + SVG + "path")
    assert not svg.findall(".//" + SVG + "text")
    assert chart["points"] == before
    assert document["document_digest"] == "a" * 64
