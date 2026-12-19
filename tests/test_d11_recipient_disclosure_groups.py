from app.modules.report.public_calculations.audit_display import (
    D11_01_DISCLOSURE_GROUPS,
    d11_01_visible_section_ids,
)
from app.modules.report.service import project_output


def test_d11_01_public_groups_cover_all_existing_sections_without_overlap():
    groups = D11_01_DISCLOSURE_GROUPS

    assert set(groups) == {
        "overall_cost_summary",
        "project_costs",
        "service_costs",
        "other_details",
    }
    section_ids = [
        section_id for section_ids in groups.values() for section_id in section_ids
    ]
    assert len(section_ids) == len(set(section_ids))
    assert set(section_ids) == {
        "overview",
        "months",
        "projects",
        "services",
        "display-evidence",
        "teams",
        "environments",
        "skus",
        "tags",
    }


def test_d11_01_service_group_keeps_service_composition_and_daily_evidence_together():
    assert d11_01_visible_section_ids({"service_costs"}) == {
        "services",
        "display-evidence",
    }


def test_d11_01_project_and_overview_groups_project_independently():
    assert d11_01_visible_section_ids({"project_costs"}) == {"projects"}
    assert d11_01_visible_section_ids({"overall_cost_summary"}) == {
        "overview",
        "months",
    }


def test_d11_01_unknown_group_does_not_expand_recipient_visibility():
    assert d11_01_visible_section_ids({"unsupported"}) == set()


def test_d11_01_recipient_pdf_projects_selected_group_and_keeps_full_output():
    body = {
        "sections": [
            {
                "id": section_id,
                "order": index,
                "title": section_id,
                "text": section_id,
                "tables": [{"id": f"table-{section_id}"}],
            }
            for index, section_id in enumerate(
                [
                    "overview",
                    "months",
                    "projects",
                    "services",
                    "display-evidence",
                    "teams",
                    "environments",
                    "skus",
                    "tags",
                ]
            )
        ],
        "followups": [],
    }
    recipient = {
        "visible_section_ids": ["service_costs"],
        "visible_source_ref_keys": [],
    }

    projected = project_output(None, body, recipient, template_id="D11-01")
    approval = project_output(None, body)

    assert [section["id"] for section in projected["sections"]] == [
        "services",
        "display-evidence",
    ]
    assert projected["sections"][0]["tables"] == [{"id": "table-services"}]
    assert projected["sections"][1]["tables"] == [
        {"id": "table-display-evidence"}
    ]
    assert [section["id"] for section in approval["sections"]] == [
        "overview",
        "months",
        "projects",
        "services",
        "display-evidence",
        "teams",
        "environments",
        "skus",
        "tags",
    ]
