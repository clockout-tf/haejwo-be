"""The persisted and public views of a report template definition."""

DOCX_MAPPING = "x-docx-mapping"
REPORT_BODY_SCHEMA = "x-report-body-schema"
REPORT_APPROVAL_SCHEMA = "x-report-approval-schema"
USER_AUTHORED_SECTIONS = "x-user-authored-sections"
FLOW_VERIFICATION_METADATA = "x-flow-verification"
FLOW_PRINT_LAYOUT = "_flow_print_layout"
_PRIVATE_KEYS = {
    DOCX_MAPPING,
    REPORT_BODY_SCHEMA,
    REPORT_APPROVAL_SCHEMA,
    USER_AUTHORED_SECTIONS,
    FLOW_VERIFICATION_METADATA,
    FLOW_PRINT_LAYOUT,
}


def public_template_schema(schema: dict) -> dict:
    return {key: value for key, value in schema.items() if key not in _PRIVATE_KEYS}


def approved_template_definition_payload(schema: dict) -> dict:
    """Include the direct-authoring policy in the approved definition hash."""
    payload = public_template_schema(schema)
    if policy := schema.get(USER_AUTHORED_SECTIONS, []):
        payload[USER_AUTHORED_SECTIONS] = policy
    return payload
