"""Optional per-column header alignment affects only ordinary table headers."""

from io import BytesIO

import pdfplumber
import pytest
from reportlab.platypus import SimpleDocTemplate

from app.modules.report.flow_pdf import _table
from app.modules.report.renderer import PdfRenderer
from tests.fixtures.pdf_fonts import pdf_font_paths
from tests.test_flow_table_bottom_rule import table_block


def render_table(policy, count=1):
    block = table_block(count)
    block["columns"][0]["title"] = "LEFTHEADER"
    block["columns"][1]["title"] = "RIGHTHEADER"
    block["style"] = {"font_size_pt": 9, "text_align": "left"}
    for cell in block["cells"]:
        cell["style"] = {"font_size_pt": 9, "text_align": "center"}
    flowable = _table(PdfRenderer(*pdf_font_paths()), block, 300, policy)
    stream = BytesIO()
    SimpleDocTemplate(
        stream,
        pagesize=(400, 200),
        leftMargin=30,
        rightMargin=30,
        topMargin=20,
        bottomMargin=20,
    ).build(flowable if isinstance(flowable, list) else [flowable])
    with pdfplumber.open(BytesIO(stream.getvalue())) as pdf:
        return [[word for word in page.extract_words()] for page in pdf.pages]


def find_word(page, text):
    return next(word for word in page if word["text"] == text)


def test_header_alignment_is_opt_in_and_preserves_body_positions():
    baseline = render_table({})[0]
    changed = render_table({"header_alignments": {"value": "right"}})[0]
    for text in ("LEFTHEADER", "namer0", "valuer0"):
        assert find_word(changed, text)["x0"] == pytest.approx(
            find_word(baseline, text)["x0"]
        )
    assert (
        find_word(changed, "RIGHTHEADER")["x0"]
        > find_word(baseline, "RIGHTHEADER")["x0"] + 30
    )


def test_explicit_left_center_and_right_order_the_header_positions():
    positions = []
    for alignment in ("left", "center", "right"):
        page = render_table({"header_alignments": {"value": alignment}})[0]
        positions.append(find_word(page, "RIGHTHEADER")["x0"])
    assert positions[0] < positions[1] < positions[2]


def test_header_alignment_repeats_after_a_page_break():
    pages = render_table({"header_alignments": {"value": "right"}}, count=20)
    assert len(pages) > 1
    positions = [find_word(page, "RIGHTHEADER")["x0"] for page in pages]
    assert positions == pytest.approx([positions[0]] * len(positions))


def test_transposed_table_ignores_ordinary_header_alignment():
    baseline = render_table({"transpose_header_column": "name"})[0]
    changed = render_table(
        {"transpose_header_column": "name", "header_alignments": {"value": "right"}}
    )[0]
    for text in ("LEFTHEADER", "RIGHTHEADER", "namer0", "valuer0"):
        assert find_word(changed, text)["x0"] == pytest.approx(
            find_word(baseline, text)["x0"]
        )


@pytest.mark.parametrize(
    "months,order,expected",
    [
        (["2024-11", "2024-12", "2025-01"], ["r0", "r1", "r2"], ["r2"]),
        (["2024-11", "2024-12", "2025-01"], ["r2", "r1", "r0"], ["r1"]),
        (["2024-11", None, "2025-01"], ["r0", "r1", "r2"], []),
        (["2024-11", "2024-12"], ["r0", "r1"], []),
        ([], [], []),
    ],
)
def test_year_separator_uses_declared_values_and_display_order(months, order, expected):
    from app.modules.report.bound_document import _row_group_separators

    rows = {
        f"r{i}": {
            "period": {
                "value": month,
                "status": "available" if month else "not_observed",
            }
        }
        for i, month in enumerate(months)
    }
    policy = {
        "row_group_rule": {
            "field_id": "period",
            "key_format": "year_month",
            "group_by": "year",
            "color": "#007F83",
            "width_pt": 1.2,
        }
    }
    assert _row_group_separators(policy, rows, order) == [
        {"row_id": row, "color": "#007F83", "width_pt": 1.2} for row in expected
    ]


def test_year_separator_rejects_invalid_declared_month_instead_of_guessing():
    from app.core.exceptions import AppError
    from app.modules.report.bound_document import _row_group_separators

    policy = {
        "row_group_rule": {
            "field_id": "period",
            "key_format": "year_month",
            "group_by": "year",
            "color": "#007F83",
            "width_pt": 1.2,
        }
    }
    with pytest.raises(AppError):
        _row_group_separators(
            policy,
            {"r0": {"period": {"value": "2024-13", "status": "available"}}},
            ["r0"],
        )


def test_declared_group_separator_draws_once_across_entire_pdf_table():
    block = table_block(3)
    block["row_separators"] = [
        {"row_id": block["row_ids"][2], "color": "#007F83", "width_pt": 1.2}
    ]
    table = _table(PdfRenderer(*pdf_font_paths()), block, 300, {"row_rule": "none"})
    stream = BytesIO()
    SimpleDocTemplate(stream).build([table])
    with pdfplumber.open(BytesIO(stream.getvalue())) as pdf:
        lines = [
            line
            for line in pdf.pages[0].lines
            if line["linewidth"] == pytest.approx(1.2)
        ]
        assert len(lines) == 1
        assert lines[0]["x1"] - lines[0]["x0"] == pytest.approx(300)
        assert lines[0]["stroking_color"] == pytest.approx((0, 127 / 255, 131 / 255))
