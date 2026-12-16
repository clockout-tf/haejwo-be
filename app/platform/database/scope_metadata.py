"""Derive indexed scope metadata from existing immutable product fields."""

from app.core.contracts import digest
from app.core.template_payload import public_template_schema


def template_fields(schema: dict) -> dict:
    definition = public_template_schema(schema)
    kind = definition.get("definition_format", "docx_v1")
    return {
        "definition_format": kind,
        "catalog_visibility": definition.get("catalog_visibility", "official"),
        "definition_digest": digest(definition) if kind == "flow_v2" else None,
        "source_definition_digest": definition.get("source_definition_digest"),
    }


def schedule_fields(defaults: dict, company_id: str | None = None) -> dict:
    context = defaults.get("work_context")
    if context is None:
        context = (
            {"kind": "company", "company_id": company_id, "org_id": None}
            if company_id
            else {"kind": "personal"}
        )
    return {
        "work_context": context,
        "completion_policy": defaults.get("completion_policy") or "independent_review",
        "scope_values": defaults.get("scope_values"),
    }


_OWNER_XOR = """
CASE owner_kind
    WHEN 'user' THEN owner_id IS NOT NULL AND owner_company_id IS NULL
    WHEN 'company' THEN owner_id IS NULL AND owner_company_id IS NOT NULL
    ELSE FALSE
END
"""
PRIMARY_SCOPE_CHECKS = {
    "report_templates": f"""
        ((owner_kind = 'public' AND owner_id IS NULL AND owner_company_id IS NULL) OR ({_OWNER_XOR}))
        AND definition_format IN ('docx_v1', 'flow_v2')
        AND catalog_visibility IN ('official', 'template_only', 'excluded')
        AND (definition_format <> 'flow_v2' OR definition_digest ~ '^[0-9a-f]{{64}}$' AND definition_digest IS NOT NULL)
    """,
    "backup_checks": _OWNER_XOR,
    "backup_preservation_choices": _OWNER_XOR,
    "deletion_tasks": f"""
        CASE WHEN access_state = 'purged' THEN owner_kind IS NULL AND owner_id IS NULL AND owner_company_id IS NULL
             ELSE {_OWNER_XOR} END
    """,
    "edit_sessions": """
        (assignment_epoch IS NULL AND authz_revision IS NULL) OR
        (assignment_epoch IS NOT NULL AND authz_revision IS NOT NULL AND assignment_epoch >= 1 AND authz_revision >= 1)
    """,
    "schedules": """
        completion_policy IN ('independent_review', 'private_finalize') AND
        CASE owner_kind
            WHEN 'company' THEN COALESCE(work_context ->> 'kind' = 'company'
                AND work_context ->> 'company_id' = CAST(owner_company_id AS TEXT), FALSE)
            WHEN 'user' THEN COALESCE(work_context ->> 'kind' = 'personal', FALSE)
            ELSE FALSE
        END
    """,
}
