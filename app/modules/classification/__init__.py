"""문서 기밀 등급 정책 공개 계약."""

from app.modules.classification.domain import (
    Capability,
    Classification,
    ConfirmationState,
    PolicySnapshot,
    ResourceRef,
    authorize_policy,
    merge_policies,
    rank,
)
from app.modules.classification.impact import access_loss_user_count
from app.modules.classification.resources import resource_file_ids

__all__ = [
    "access_loss_user_count",
    "resource_file_ids",
    "Capability",
    "Classification",
    "ConfirmationState",
    "PolicySnapshot",
    "ResourceRef",
    "authorize_policy",
    "merge_policies",
    "rank",
]

from app.modules.classification.changes import (
    company_pc_source_default,
    decide_policy_request,
    get_source_default,
    list_policy_requests,
    preview_policy_change,
    read_company_pc_source_default,
    read_source_default,
    record_company_pc_source_default_event,
    record_company_pc_source_designation_event,
    replay_request,
    request_policy_change,
    set_company_pc_source_default,
    set_source_default,
    visible_source_defaults,
)
from app.modules.classification.service import (
    authorize_delivery_boundary,
    authorize_file_export,
    authorize_internal_output,
    authorize_policy_access,
    authorize_report_review_read,
    authorize_resource_access,
    create_from_source,
    effective_policy,
    inherit_policy,
    initialize_policy,
    input_resources,
    lock_report_policy_graph,
    policy_summary,
)

__all__ += [
    "authorize_delivery_boundary",
    "authorize_report_review_read",
    "authorize_internal_output",
    "authorize_policy_access",
    "authorize_file_export",
    "authorize_resource_access",
    "create_from_source",
    "effective_policy",
    "inherit_policy",
    "input_resources",
    "lock_report_policy_graph",
    "initialize_policy",
    "policy_summary",
    "preview_policy_change",
    "request_policy_change",
    "decide_policy_request",
    "list_policy_requests",
    "replay_request",
    "get_source_default",
    "company_pc_source_default",
    "read_source_default",
    "read_company_pc_source_default",
    "record_company_pc_source_default_event",
    "record_company_pc_source_designation_event",
    "set_company_pc_source_default",
    "set_source_default",
    "visible_source_defaults",
]
