"""Render, approve, and send separate audiences through the local adapter."""

from tests.test_company_workflows import company_case

__all__ = ["company_case"]


def _recipient(address, group):
    return {
        "email": address,
        "address_kind": "to",
        "recipient_role": "recipient",
        "visible_section_ids": [group],
        "attachment_ref_ids": [],
        "required_recipient": True,
    }
