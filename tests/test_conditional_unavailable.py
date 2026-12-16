"""A conditional finding can expose a separate fixed unavailable warning."""

from copy import deepcopy

import pytest

from app.core.exceptions import AppError
from app.core.template_payload import FLOW_PRINT_LAYOUT
from app.modules.report.flow_print_layout import (
    inactive_blocks,
    inactive_writing_fields,
    validate_profile,
    validate_row_cell_bindings,
)


def definition(*, with_warning=True):
    condition = {
        "sample_field": "samples",
        "matches_field": "matches",
        "block_ids": ["finding_title", "finding_text"],
    }
    if with_warning:
        condition["unavailable_block_ids"] = ["warning"]
    blocks = [
        {
            "id": "finding_title",
            "kind": "field",
            "binding": {"origin": "authored", "field_id": "title"},
        },
        {
            "id": "finding_text",
            "kind": "field",
            "binding": {"origin": "authored", "field_id": "text"},
        },
        {"id": "warning", "kind": "fixed"},
    ]
    return {
        "document_spec": {"blocks": blocks},
        FLOW_PRINT_LAYOUT: {"version": 1, "conditional_groups": [condition]},
    }


def fact(value, status="available"):
    return {"value": value, "status": status}


@pytest.mark.parametrize(
    ("samples", "matches", "hidden", "inactive"),
    [
        (fact(10), fact(2), {"warning"}, set()),
        (
            fact(10),
            fact(0),
            {"warning", "finding_title", "finding_text"},
            {"title", "text"},
        ),
        (fact(0), fact(0), {"finding_title", "finding_text"}, {"title", "text"}),
        (
            fact(None, "not_observed"),
            fact(0),
            {"finding_title", "finding_text"},
            {"title", "text"},
        ),
        (
            fact(10),
            fact(None, "not_observed"),
            {"finding_title", "finding_text"},
            {"title", "text"},
        ),
        (fact("10"), fact("2"), {"warning"}, set()),
    ],
)
def test_state_switches_findings_and_writing_fields(samples, matches, hidden, inactive):
    data = definition()
    facts = {"samples": samples, "matches": matches}
    assert inactive_blocks(data, facts) == hidden
    assert inactive_writing_fields(data, facts) == inactive


def test_existing_policy_retains_no_sample_behavior():
    data = definition(with_warning=False)
    assert inactive_blocks(data, {"samples": fact(0), "matches": fact(0)}) == set()
    assert inactive_blocks(data, {"samples": fact(10), "matches": fact(0)}) == {
        "finding_title",
        "finding_text",
    }


def test_warning_blocks_must_be_fixed_existing_nonempty_and_disjoint():
    data = definition()
    validate_profile(data[FLOW_PRINT_LAYOUT], data["document_spec"])
    for warnings in ([], ["missing"], ["finding_title"]):
        changed = deepcopy(data)
        changed[FLOW_PRINT_LAYOUT]["conditional_groups"][0]["unavailable_block_ids"] = (
            warnings
        )
        with pytest.raises(AppError):
            validate_profile(changed[FLOW_PRINT_LAYOUT], changed["document_spec"])


def visibility_definition():
    data = definition()
    data["fields"] = [
        {"field_id": "show_summary", "origin": "facts", "value_type": "boolean"}
    ]
    data[FLOW_PRINT_LAYOUT] = {
        "version": 1,
        "conditional_visibility": [
            {
                "field_id": "show_summary",
                "equals": True,
                "block_ids": ["finding_title", "finding_text"],
            }
        ],
    }
    return data


@pytest.mark.parametrize("decision", [True, False])
def test_readonly_visibility_keeps_group_and_writing_state_consistent(decision):
    data = visibility_definition()
    validate_profile(data[FLOW_PRINT_LAYOUT], data["document_spec"])
    validate_row_cell_bindings(data)
    facts = {"show_summary": fact(decision)}
    assert inactive_blocks(data, facts) == (
        set() if decision else {"finding_title", "finding_text"}
    )
    assert inactive_writing_fields(data, facts) == (
        set() if decision else {"title", "text"}
    )


@pytest.mark.parametrize(
    "decision", [None, fact(None, "not_observed"), fact(0), fact("false")]
)
def test_unknown_visibility_cannot_silently_remove_required_content(decision):
    facts = {} if decision is None else {"show_summary": decision}
    with pytest.raises(AppError):
        inactive_blocks(visibility_definition(), facts)


def test_visibility_rejects_authored_or_numeric_decisions_and_unknown_targets():
    for change in ({"origin": "authored"}, {"value_type": "integer"}):
        data = visibility_definition()
        data["fields"][0].update(change)
        with pytest.raises(AppError):
            validate_row_cell_bindings(data)
    for targets in (["missing"], []):
        data = visibility_definition()
        data[FLOW_PRINT_LAYOUT]["conditional_visibility"][0]["block_ids"] = targets
        with pytest.raises(AppError):
            validate_profile(data[FLOW_PRINT_LAYOUT], data["document_spec"])
