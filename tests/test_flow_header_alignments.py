"""Validate header alignment targets and remove hidden recipient columns."""

from copy import deepcopy

import pytest

from app.core.exceptions import AppError
from app.modules.report.flow_print_layout import project_profile, validate_profile

SPECIFICATION = {
    "blocks": [
        {
            "id": "records",
            "kind": "table",
            "columns": [{"id": "label"}, {"id": "value"}, {"id": "secret"}],
        }
    ]
}
PROFILE = {
    "version": 1,
    "tables": {
        "records": {
            "column_widths_pct": {"label": 40, "value": 30, "secret": 30},
            "header_alignments": {
                "label": "left",
                "value": "center",
                "secret": "right",
            },
        }
    },
}


def test_header_alignment_rejects_unknown_columns_and_invalid_values():
    validate_profile(PROFILE, SPECIFICATION)
    for bad_key, bad_value in (("missing", "center"), ("value", "justify")):
        invalid = deepcopy(PROFILE)
        invalid["tables"]["records"]["header_alignments"] = {bad_key: bad_value}
        with pytest.raises(AppError):
            validate_profile(invalid, SPECIFICATION)


def test_header_alignment_projects_with_visible_column_widths():
    visible = deepcopy(SPECIFICATION["blocks"])
    visible[0]["columns"] = [{"id": "label"}, {"id": "value"}]
    projected = project_profile(PROFILE, visible, ordered=False)["tables"]["records"]
    assert projected["header_alignments"] == {"label": "left", "value": "center"}
    assert projected["column_widths_pct"] == {"label": 40, "value": 30}
    assert PROFILE["tables"]["records"]["header_alignments"]["secret"] == "right"


def test_omitted_header_alignment_keeps_legacy_projection():
    profile = deepcopy(PROFILE)
    del profile["tables"]["records"]["header_alignments"]
    validate_profile(profile, SPECIFICATION)
    projected = project_profile(profile, SPECIFICATION["blocks"], ordered=False)
    assert "header_alignments" not in projected["tables"]["records"]


def test_group_header_alignment_follows_recipient_visible_columns():
    profile = {
        "version": 1,
        "tables": {
            "records": {
                "column_groups": [
                    {
                        "id": "grouped",
                        "title": "Combined",
                        "column_ids": ["value", "secret"],
                    }
                ],
                "header_alignments": {"label": "left", "grouped": "center"},
            }
        },
    }
    validate_profile(profile, SPECIFICATION)
    visible = deepcopy(SPECIFICATION["blocks"])
    visible[0]["columns"] = [{"id": "label"}, {"id": "value"}]
    projected = project_profile(profile, visible, ordered=False)["tables"]["records"]
    assert projected["header_alignments"] == {"label": "left", "grouped": "center"}
    assert projected["column_groups"][0]["column_ids"] == ["value"]
    visible[0]["columns"] = [{"id": "label"}]
    projected = project_profile(profile, visible, ordered=False)["tables"]["records"]
    assert projected["header_alignments"] == {"label": "left"}
    assert projected["column_groups"] == []
