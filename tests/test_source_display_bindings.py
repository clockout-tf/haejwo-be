from copy import deepcopy
from decimal import Decimal

import pytest

from app.core.exceptions import AppError
from app.modules.report.public_calculations.bindings import ReportValues


def values():
    return ReportValues(
        {},
        {("overview", "p99"): Decimal("20.85")},
        {
            "llm-risk": [
                {"value": Decimal("57.35"), "level_number": 3},
                {"value": 1, "level_number": 1},
                {"value": Decimal("20.85"), "level_number": 3},
                {"value": Decimal("8.25"), "level_number": 2},
            ]
        },
    )


def test_original_compound_source_display_rounds_once_and_preserves_typed_numbers():
    data = values()
    before = deepcopy(data)
    result = data.read(
        {
            "kind": "display",
            "source": {
                "kind": "compound",
                "parts": [
                    "DoS 입력 ",
                    {
                        "kind": "cell",
                        "table": "llm-risk",
                        "row": 0,
                        "key": "value",
                        "format": "pct_two",
                    },
                    " · P99 ",
                    {
                        "kind": "metric",
                        "section": "overview",
                        "metric": "p99",
                        "format": "two",
                    },
                    "초",
                ],
            },
        }
    )
    assert result == "DoS 입력 57.35% · P99 20.85초"
    assert data == before


def test_original_aggregate_level_keeps_the_declared_four_level_label():
    assert (
        values().read(
            {
                "kind": "display",
                "source": {
                    "kind": "compound",
                    "parts": [
                        "4 단계 중 ",
                        {
                            "kind": "aggregate",
                            "table": "llm-risk",
                            "key": "level_number",
                            "op": "max",
                        },
                        " 단계",
                    ],
                },
            }
        )
        == "4 단계 중 3 단계"
    )


def test_unobserved_source_part_is_not_fabricated_or_partially_confirmed():
    data = values()
    data.metrics["overview", "p99"] = None
    assert (
        data.read(
            {
                "kind": "display",
                "source": {
                    "kind": "compound",
                    "parts": [
                        "P99 ",
                        {
                            "kind": "metric",
                            "section": "overview",
                            "metric": "p99",
                            "format": "two",
                        },
                        "초",
                    ],
                },
            }
        )
        is None
    )


def test_unsupported_source_formatter_fails_instead_of_changing_meaning():
    with pytest.raises(AppError):
        values().read(
            {
                "kind": "display",
                "source": {
                    "kind": "metric",
                    "section": "overview",
                    "metric": "p99",
                    "format": "estimated",
                },
            }
        )


def test_source_numeric_placeholder_keeps_declared_prefix_and_unit_once():
    data = values()
    source = {
        "kind": "cell",
        "table": "llm-risk",
        "row": 0,
        "key": "value",
        "format": "pct_two",
    }
    assert (
        data.read({"kind": "display", "source": source, "template": "전체 대비 [%]"})
        == "전체 대비 57.35%"
    )
    assert (
        data.read({"kind": "display", "source": source, "template": "[비율] %"})
        == "57.35%"
    )


def test_preformatted_source_text_is_not_given_the_template_prefix_twice():
    data = values()
    data.result["rate"] = "시간당 794건"
    assert (
        data.read(
            {
                "kind": "display",
                "source": {"kind": "root", "key": "rate"},
                "template": "시간당 [건]",
            }
        )
        == "시간당 794건"
    )


@pytest.mark.parametrize(
    ("value", "formatting", "expected"),
    [
        (20000, "integer", "20,000"),
        (0, "integer", "0"),
        (Decimal("20.005"), "two", "20.01"),
        (Decimal("-0.004"), "pct_two", "0.00%"),
        (None, "integer", None),
    ],
)
def test_explicit_source_formats_preserve_grouping_precision_zero_and_missing(
    value, formatting, expected
):
    data = values()
    data.metrics["overview", "p99"] = value
    assert (
        data.read(
            {
                "kind": "display",
                "source": {
                    "kind": "metric",
                    "section": "overview",
                    "metric": "p99",
                    "format": formatting,
                },
            }
        )
        == expected
    )


@pytest.mark.parametrize("declare_parent_link", [False, True])
def test_nested_rows_join_only_their_parent_and_preserve_legacy_shape(
    declare_parent_link,
):
    from app.modules.report.public_calculations.bindings import locked_fields

    parents = [
        {
            "date": "2025-01-30",
            "resources": [{"id": "shared", "cost": Decimal("12.5")}],
        },
        {"date": "2025-02-01", "resources": [{"id": "shared", "cost": Decimal("7")}]},
        {"date": "2025-02-02", "resources": []},
    ]
    definition = {
        "fields": [
            {"field_id": name, "origin": "facts", "value_type": "rows"}
            for name in ("parents", "children")
        ],
        "facts_schema": {
            "properties": {
                "children": {
                    "properties": {
                        "rows": {
                            "patternProperties": {
                                "^r_": {
                                    "properties": {"parent_row_id": {}}
                                    if declare_parent_link
                                    else {}
                                }
                            }
                        }
                    }
                }
            }
        },
    }
    source = {"kind": "path", "keys": ["parents"]}
    mapping = {
        "parents": {
            "kind": "rows",
            "source": source,
            "row_id_key": "date",
            "columns": {"date": {"source": "date", "type": "text", "unit": "none"}},
        },
        "children": {
            "kind": "nested_rows",
            "source": source,
            "rows_field": "resources",
            "parent_keys": ["date"],
            "child_keys": ["id"],
            "parent_row_identity": {"row_id_key": "date"},
            "columns": {
                "cost": {
                    "source": "cost",
                    "type": "decimal",
                    "unit": "cost_source_unit",
                }
            },
            "extension_columns": {
                "parent_row_id": {
                    "source": "parent_row_id",
                    "type": "text",
                    "unit": "none",
                }
            },
        },
    }
    result = {"sections": [], "parents": parents}
    before = deepcopy(result)
    facts = locked_fields(definition, mapping, result, {"default": "e_source"})
    assert result == before
    children = facts["children"]
    assert len(children["order"]) == len(set(children["order"])) == 2
    parent_ids = facts["parents"]["order"]
    for index, child in enumerate(children["rows"].values()):
        assert child["cost"]["value"] == ("12.5", "7")[index]
        if declare_parent_link:
            assert child["parent_row_id"]["value"] == parent_ids[index]
            assert child["parent_row_id"]["value"] != parent_ids[2]
            assert child["parent_row_id"]["evidence_ids"] == ["e_source"]
        else:
            assert set(child) == {"cost"}
    result["parents"].reverse()
    reversed_facts = locked_fields(definition, mapping, result, {"default": "e_source"})
    assert reversed_facts["children"]["rows"] == children["rows"]
    assert reversed_facts["children"]["order"] == list(reversed(children["order"]))


@pytest.mark.parametrize(
    "expected,actual,column,matched",
    [
        ("2", "2", "day", True),
        ("3", "2", "day", False),
        (None, None, "day", False),
        ("2", "2", "other", False),
        ("0", "0", "day", True),
    ],
)
def test_declared_fact_match_style_never_guesses_or_matches_missing_values(
    expected, actual, column, matched
):
    from app.modules.report.bound_document import _matched_fact_cell_style

    style = {"background": "#007F83", "foreground": "#FFFFFF", "bold": True}
    policy = {
        "match_fact_cell_style": {
            "fact_field_id": "selected",
            "column_ids": ["day"],
            "style": style,
        }
    }
    facts = {
        "selected": {
            "value": expected,
            "status": "available" if expected is not None else "not_observed",
        }
    }
    value = {
        "value": actual,
        "status": "available" if actual is not None else "not_observed",
    }
    before = deepcopy((facts, value))
    assert _matched_fact_cell_style(policy, column, value, facts) == (
        style if matched else {}
    )
    assert (facts, value) == before
    assert _matched_fact_cell_style({}, column, value, facts) == {}


@pytest.mark.parametrize(
    "count,highlighted",
    [(0, False), (1, True), (999, True), (None, False), ("1", False), (True, False)],
)
def test_positive_count_highlight_is_typed_and_excludes_zero_or_missing(
    count, highlighted
):
    from app.modules.report.bound_document import _positive_count_background_styles

    rows = {
        "sample": {
            "events": {
                "value": count,
                "status": "available" if count is not None else "not_observed",
            }
        }
    }
    policy = {"positive_count_background": {"field_id": "events", "color": "#FCEDEB"}}
    assert _positive_count_background_styles(policy, rows) == (
        {"sample": {"background": "#FCEDEB"}} if highlighted else {}
    )
    assert _positive_count_background_styles({}, rows) == {}


def test_mapped_row_condition_omits_missing_but_preserves_observed_zero():
    from app.modules.report.public_calculations.bindings import _rows

    observations = ReportValues(
        {},
        {},
        {
            "events": [
                {"scenario": "zero", "count": 0},
                {"scenario": "positive", "count": 2},
            ]
        },
    )
    binding = {
        "kind": "mapped_rows",
        "rows": [
            {
                "id": scenario,
                "when_exists": {
                    "kind": "cell",
                    "table": "events",
                    "row": None,
                    "key": "count",
                    "match": {"scenario": scenario},
                },
                "values": {"name": {"kind": "literal", "value": scenario}},
            }
            for scenario in ("missing", "zero", "positive")
        ],
        "columns": {"name": {"source": "name", "type": "text", "unit": "none"}},
    }
    result = _rows(binding, observations, "e_observation")
    assert result["order"] == ["zero", "positive"]
    assert result["rows"]["zero"]["name"]["value"] == "zero"
    binding["rows"][0].pop("when_exists")
    assert _rows(binding, observations, "e_observation")["order"] == [
        "missing",
        "zero",
        "positive",
    ]


def test_running_header_uses_formatted_visible_fact_and_hides_private_values():
    from app.modules.report.flow_print_layout import project_profile

    profile = {
        "version": 1,
        "header_right_text": "old-reference",
        "header_right_block_ids": ["month"],
    }
    before = deepcopy(profile)
    result = project_profile(
        profile, [{"id": "month", "kind": "field", "text": "2026-12"}], ordered=False
    )
    assert result["header_right_text"] == "2026-12"
    assert result["header_right_block_ids"] == ["month"]
    assert project_profile(profile, [], ordered=False)["header_right_text"] == ""
    assert project_profile(profile, [], ordered=False)["header_right_block_ids"] == []
    assert profile == before
