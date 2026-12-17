"""최신 정책 조회, 생성 및 파생물 상속. 기존 ACL은 각 자원 소유자가 확인한다."""

from collections.abc import Sequence
from dataclasses import asdict, replace
from datetime import timedelta

from app.core.exceptions import AppError, require
from app.modules.classification.domain import (
    Capability,
    PolicySnapshot,
    ResourceRef,
    authorize_policy,
    merge_policies,
)
from app.modules.classification.resources import (
    has_explicit_read_grant,
    require_boundary,
    resource_row,
)
from app.platform.database.store import UnitOfWork


def _snapshot(kind: str, resource_id: str, row: dict | None) -> PolicySnapshot:
    if row is None:
        return PolicySnapshot(kind, resource_id)
    fields = PolicySnapshot.__dataclass_fields__
    return PolicySnapshot(**{key: value for key, value in row.items() if key in fields})


def input_resources(u: UnitOfWork, kind: str, resource_id: str) -> list[ResourceRef]:
    """실제 사용한 버전의 원본 식별자를 통해 현재 정책을 다시 합성한다."""
    if kind == "transcript":
        transcript = u.get("transcripts", resource_id)
        return [ResourceRef("recording", transcript["recording_id"])]
    if kind != "report":
        return []
    refs = set()
    for revision in u.rows("report_revisions", report_id=resource_id):
        for source in revision.get("source_refs") or []:
            version_id = source.get("version_id")
            if source.get("kind") == "document":
                version = u.get("document_versions", version_id)
                refs.add(("document", version["document_id"]))
            elif source.get("kind") in {"transcript", "recording"}:
                refs.add(("transcript", version_id))
    return [ResourceRef(*ref) for ref in sorted(refs)]


def effective_policy(
    u: UnitOfWork, resource_type: str, resource_id: str
) -> PolicySnapshot:
    resource_row(u, resource_type, resource_id)
    own = _snapshot(
        resource_type,
        resource_id,
        u.one(
            "classification_policies",
            resource_type=resource_type,
            resource_id=resource_id,
        ),
    )
    inputs = input_resources(u, resource_type, resource_id)
    if not inputs:
        return own
    inherited = [
        effective_policy(u, ref.resource_type, ref.resource_id) for ref in inputs
    ]
    manual = [own] if resource_type == "transcript" else []
    if resource_type == "report":
        # 상속 당시 등급을 고정 하한으로 재사용하면 원본 반려 후에도 제한이
        # 남는다. 보고서 자체 상향 요청만 별도의 하한으로 유지한다.
        for request in u.rows(
            "classification_requests", resource_type="report", resource_id=resource_id
        ):
            if request["status"] not in {
                "pending",
                "approved",
                "expired",
                "owner_confirmed",
            }:
                continue
            previous = PolicySnapshot(**request["previous_policy"])
            from app.modules.classification.domain import rank

            if request["status"] in {"pending", "expired"} and (
                rank(request["requested_classification"])
                < rank(previous.classification)
                or (
                    previous.owner_only_read
                    and not request["requested_owner_only_read"]
                )
            ):
                continue
            manual.append(
                replace(
                    own,
                    classification=request["requested_classification"],
                    confirmation_state="confirmed",
                    owner_only_read=request["requested_owner_only_read"],
                    sole_viewer_user_id=request["requested_sole_viewer_user_id"],
                    reassessment_state="ready",
                )
            )
    try:
        merged = merge_policies(
            tuple(manual + inherited), resource=ResourceRef(resource_type, resource_id)
        )
    except ValueError:
        raise AppError("CLASSIFICATION_DENIED", 403) from None
    return replace(
        merged,
        policy_version=own.policy_version,
        reassessment_state=(
            own.reassessment_state
            if own.reassessment_state != "ready"
            else merged.reassessment_state
        ),
    )


def policy_summary(u: UnitOfWork, resource_type: str, resource_id: str) -> dict:
    policy = effective_policy(u, resource_type, resource_id)
    own = u.one(
        "classification_policies", resource_type=resource_type, resource_id=resource_id
    )
    return {
        "current_classification": own["classification"]
        if own
        else policy.classification,
        "effective_classification": policy.classification,
        "confirmation_state": policy.confirmation_state,
        "owner_only_read": policy.owner_only_read,
        "sole_viewer_user_id": policy.sole_viewer_user_id,
        "policy_version": policy.policy_version,
    }


def authorize_resource_access(
    u: UnitOfWork,
    actor_id: str,
    resource_type: str,
    resource_id: str,
    capability: Capability,
) -> PolicySnapshot:
    policy = effective_policy(u, resource_type, resource_id)
    return authorize_policy_access(u, actor_id, policy, capability)


def authorize_policy_access(
    u: UnitOfWork, actor_id: str, policy: PolicySnapshot, capability: Capability
) -> PolicySnapshot:
    """영향 미리보기와 실제 접근이 동일한 정책 판정 규칙을 사용한다."""
    from app.modules.auth import active_user_by_id

    row = resource_row(u, policy.resource_type, policy.resource_id)
    require(active_user_by_id(u, actor_id), "CLASSIFICATION_DENIED", 403)
    if policy.classification == "L2" or (
        policy.classification == "L3" and row.get("owner_company_id")
    ):
        require_boundary(u, actor_id, row)
    if policy.classification == "L3":
        require(
            has_explicit_read_grant(
                u, actor_id, policy.resource_type, policy.resource_id
            ),
            "CLASSIFICATION_DENIED",
            403,
        )
        if policy.resource_type == "report":
            for source in input_resources(u, "report", policy.resource_id):
                authorize_resource_access(
                    u, actor_id, source.resource_type, source.resource_id, "read"
                )
    allowed = authorize_policy(policy, actor_id, capability)
    # L2 needs destination/proof context which this generic gate cannot attest.
    # Missing model non-retention evidence or destination scope must fail closed.
    if policy.classification == "L2" and capability != "read":
        allowed = False
    require(allowed, "CLASSIFICATION_DENIED", 403)
    return policy


def authorize_file_export(u: UnitOfWork, actor_id: str, file_ref_id: str) -> None:
    """기존 파일 ACL 확인 후 원본과 파생 출력의 현재 반출 정책을 검사한다."""
    ref = u.get("file_refs", file_ref_id)
    kind = ref["kind"]
    if kind == "source":
        version = u.get("document_versions", ref["resource_id"])
        resource_type, resource_id = "document", version["document_id"]
    elif kind in {"chunk", "audio"}:
        resource_type = "recording"
        resource_id = (
            u.get("audio_chunks", ref["resource_id"])["recording_id"]
            if kind == "chunk"
            else ref["resource_id"]
        )
    elif kind in {"report_pdf", "recipient_pdf"}:
        output = u.get("report_outputs", ref["resource_id"])
        revision = u.get("report_revisions", output["revision_id"])
        resource_type, resource_id = "report", revision["report_id"]
    elif kind in {"backup_pdf", "backup_json", "backup_manifest"}:
        package = u.get("backup_packages", ref["resource_id"])
        revision = u.get("report_revisions", package["revision_id"])
        resource_type, resource_id = "report", revision["report_id"]
    else:
        # 양식 정의 자체는 기밀 분류 대상이 아니다.
        require(
            kind
            in {
                "report_template",
                "template_markdown",
                "template_docx",
                "template_source",
            },
            "CLASSIFICATION_DENIED",
            403,
        )
        return
    authorize_resource_access(u, actor_id, resource_type, resource_id, "export")


def authorize_internal_output(
    u: UnitOfWork, actor_id: str, resource_type: str, resource_id: str
) -> PolicySnapshot:
    """승인 검토를 위한 서버 내부 출력. 파일 반출은 별도 경계에서 검사한다."""
    policy = authorize_resource_access(u, actor_id, resource_type, resource_id, "read")
    require(
        policy.classification != "L3" and policy.confirmation_state == "confirmed",
        "CLASSIFICATION_DENIED",
        403,
    )
    return policy


def authorize_delivery_boundary(
    u: UnitOfWork,
    actor_id: str,
    resource_type: str,
    resource_id: str,
    recipient_user_ids: Sequence[str | None],
) -> PolicySnapshot:
    """승인 스냅샷·기존 수신 권한을 확인한 호출자가 수신 경계를 재검사한다."""
    from app.modules.auth import active_user_by_id, companies

    policy = authorize_internal_output(u, actor_id, resource_type, resource_id)
    if policy.classification == "L1":
        return policy
    require(bool(recipient_user_ids), "CLASSIFICATION_DENIED", 403)
    row = resource_row(u, resource_type, resource_id)
    for recipient_id in recipient_user_ids:
        require(
            recipient_id and active_user_by_id(u, recipient_id),
            "CLASSIFICATION_DENIED",
            403,
        )
        if company_id := row.get("owner_company_id"):
            # 메일 도메인이나 과거 소속을 경계 증거로 사용하지 않는다.
            member = companies.membership(u, company_id, recipient_id)
            require(member and member["active"], "CLASSIFICATION_DENIED", 403)
        else:
            require(recipient_id == row.get("owner_id"), "CLASSIFICATION_DENIED", 403)
    return policy


def audit_policy(
    u: UnitOfWork,
    actor: str | None,
    before: PolicySnapshot,
    after: PolicySnapshot,
    event: str,
    *,
    request_id=None,
    reason=None,
) -> None:
    u.add(
        "classification_audit_events",
        resource_type=after.resource_type,
        resource_id=after.resource_id,
        actor_user_id=actor,
        request_id=request_id,
        event_type=event,
        policy_version=after.policy_version,
        before_policy=asdict(before),
        after_policy=asdict(after),
        reason=reason,
        expires_at=u.timestamp + timedelta(days=180),
    )


def save_policy(u: UnitOfWork, policy: PolicySnapshot, actor: str | None) -> None:
    filters = {"resource_type": policy.resource_type, "resource_id": policy.resource_id}
    values = {key: value for key, value in asdict(policy).items() if key not in filters}
    values.update(updated_by=actor, updated_at=u.timestamp)
    row = u.one("classification_policies", **filters, lock=True)
    if row:
        u.change("classification_policies", {"id": row["id"]}, **values)
    else:
        u.add("classification_policies", **filters, **values)


def initialize_policy(
    u: UnitOfWork,
    resource_type: str,
    resource_id: str,
    classification: str | None,
    updated_by: str | None,
) -> PolicySnapshot:
    resource_row(u, resource_type, resource_id, lock=True)
    existing = u.one(
        "classification_policies", resource_type=resource_type, resource_id=resource_id
    )
    if existing:
        return effective_policy(u, resource_type, resource_id)
    policy = PolicySnapshot(
        resource_type,
        resource_id,
        classification or "L2",
        "confirmed" if classification else "unconfirmed",
    )
    save_policy(u, policy, updated_by)
    audit_policy(
        u, updated_by, PolicySnapshot(resource_type, resource_id), policy, "initialized"
    )
    return policy


def create_from_source(
    u: UnitOfWork,
    resource_type: str,
    resource_id: str,
    source_id: str | None,
    scope_type: str,
    scope_id: str,
    updated_by: str | None,
    *,
    initial_classification: str | None = None,
) -> PolicySnapshot:
    row = (
        u.one(
            "classification_source_defaults",
            source_id=source_id,
            scope_type=scope_type,
            scope_id=scope_id,
        )
        if source_id
        else None
    )
    return initialize_policy(
        u,
        resource_type,
        resource_id,
        initial_classification or (row["classification_default"] if row else None),
        updated_by,
    )


def inherit_policy(
    u: UnitOfWork,
    resource_type: str,
    resource_id: str,
    inputs: Sequence[ResourceRef],
    updated_by: str | None,
) -> PolicySnapshot:
    resource_row(u, resource_type, resource_id, lock=True)
    before = effective_policy(u, resource_type, resource_id)
    policies = tuple(
        effective_policy(u, ref.resource_type, ref.resource_id) for ref in inputs
    )
    policy = merge_policies(policies, resource=ResourceRef(resource_type, resource_id))
    stored = u.one(
        "classification_policies", resource_type=resource_type, resource_id=resource_id
    )
    if stored:
        policy = merge_policies(
            (before, policy), resource=ResourceRef(resource_type, resource_id)
        )
        policy = replace(policy, policy_version=stored["policy_version"] + 1)
    save_policy(u, policy, updated_by)
    audit_policy(u, updated_by, before, policy, "inherited")
    return policy
