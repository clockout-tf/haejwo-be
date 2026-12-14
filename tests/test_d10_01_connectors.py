"""D10 source relationship lines follow visible reflowing regions."""

import json
from copy import deepcopy
from io import BytesIO
from pathlib import Path

import pytest
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import SimpleDocTemplate, Spacer

from app.core.exceptions import AppError
from app.modules.report.flow_pdf_regions import (
    ConnectedRegions,
    ParallelRegions,
    Region,
)
from app.modules.report.flow_print_layout import project_profile, validate_profile

ROOT = Path(__file__).resolve().parents[1]
CONNECTOR = {"direction": "horizontal", "color": "#177D85", "width_pt": 1.5}
VERTICAL = {"direction": "from_above", "color": "#177D85", "width_pt": 1.5}


class RecordingCanvas:
    def __init__(self):
        self.lines = []

    def saveState(self):
        pass

    def restoreState(self):
        pass

    def translate(self, *_):
        pass

    def setStrokeColor(self, *_):
        pass

    def setLineWidth(self, *_):
        pass

    def line(self, *points):
        self.lines.append(points)


def _regions():
    upper = ParallelRegions(
        tuple(Region(100, (Spacer(1, 30),)) for _ in range(3)), 8, CONNECTOR
    )
    lower = ParallelRegions((Region(100, (Spacer(1, 20),)),), 0)
    return upper, lower


def test_connected_rows_draw_two_horizontal_and_one_centered_vertical_line():
    upper, lower = _regions()
    canvas = RecordingCanvas()
    diagram = ConnectedRegions(upper, lower, 16, VERTICAL)
    assert diagram.wrapOn(canvas, 316, 1000) == (316, 66)
    diagram.drawOn(canvas, 0, 0)
    assert canvas.lines == [(100, 15, 108, 15), (208, 15, 216, 15), (158, 20, 158, 36)]


def test_page_split_drops_vertical_and_split_regions_drop_horizontal_connectors():
    upper, lower = _regions()
    diagram = ConnectedRegions(upper, lower, 16, VERTICAL)
    parts = diagram.splitOn(RecordingCanvas(), 316, 40)
    assert len(parts) == 3 and parts[0] is upper and parts[2] is lower
    split_row = ParallelRegions(
        tuple(
            Region(100, (Spacer(1, 10), Spacer(1, 10), Spacer(1, 10))) for _ in range(3)
        ),
        8,
        CONNECTOR,
    )
    fragments = split_row.splitOn(RecordingCanvas(), 316, 15)
    assert len(fragments) == 2
    assert all(fragment.connector is None for fragment in fragments)


def test_actual_pdf_split_never_draws_a_vertical_orphan(monkeypatch):
    lines = []
    original = Canvas.line

    def record(canvas, x1, y1, x2, y2):
        lines.append((x1, y1, x2, y2))
        return original(canvas, x1, y1, x2, y2)

    monkeypatch.setattr(Canvas, "line", record)
    upper, _ = _regions()
    lower = ParallelRegions((Region(100, (Spacer(1, 40),)),), 0)
    document = SimpleDocTemplate(
        BytesIO(),
        pagesize=(350, 90),
        topMargin=0,
        bottomMargin=0,
        leftMargin=0,
        rightMargin=0,
    )
    document.build([ConnectedRegions(upper, lower, 16, VERTICAL)])
    assert len(lines) == 2
    assert all(y1 == y2 for _, y1, _, y2 in lines)


def test_hidden_middle_or_lower_region_never_leaves_an_orphan_connector():
    profile = {
        "version": 1,
        "rows": [
            {
                "regions": [
                    {"width_pct": 33, "block_ids": ["left"]},
                    {"width_pct": 34, "block_ids": ["middle"]},
                    {"width_pct": 33, "block_ids": ["right"]},
                ],
                "gap_pt": 8,
                "connector": CONNECTOR,
            },
            {
                "regions": [{"width_pct": 33, "block_ids": ["lower"]}],
                "space_before_pt": 16,
                "connector": VERTICAL,
            },
        ],
    }
    full = [
        {"id": key, "kind": "field"} for key in ("left", "middle", "right", "lower")
    ]
    complete = project_profile(profile, full, ordered=False)
    assert complete["rows"][0]["connector"] == CONNECTOR
    assert complete["rows"][1]["connector"] == VERTICAL
    projected = project_profile(
        profile, [block for block in full if block["id"] != "middle"], ordered=False
    )
    assert all("connector" not in row for row in projected["rows"])
    projected = project_profile(
        profile, [block for block in full if block["id"] != "lower"], ordered=False
    )
    assert (
        len(projected["rows"]) == 1 and projected["rows"][0]["connector"] == CONNECTOR
    )


def test_profile_rejects_unanchored_or_interrupted_connectors():
    definition = json.loads(
        (ROOT / "tests/fixtures/reports/D10-01-definition.json").read_text()
    )
    profile = json.loads(
        (ROOT / "app/use_cases/print_layouts/D10-01.json").read_text()
    )["print_layout"]
    validate_profile(profile, definition["document_spec"])
    changed = deepcopy(profile)
    lower = next(
        row
        for row in changed["rows"]
        if row.get("connector", {}).get("direction") == "from_above"
    )
    lower["page_break_before"] = True
    with pytest.raises(AppError):
        validate_profile(changed, definition["document_spec"])
