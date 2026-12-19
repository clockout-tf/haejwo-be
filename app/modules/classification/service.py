"""최신 정책 조회, 생성 및 파생물 상속. 기존 ACL은 각 자원 소유자가 확인한다."""

from collections.abc import Callable, Sequence
from dataclasses import asdict, replace
from datetime import datetime, timedelta
from uuid import UUID

from app.core.exceptions import AppError, require
from app.modules.auth import active_user_by_id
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
    resource_file_ids,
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
    from app.modules.document import classification_version
    from app.modules.report import classification_revisions
    from app.modules.transcription import classification_transcript

    if kind == "transcript":
        transcript = classification_transcript(u, resource_id)
        require(
            transcript is not None,
            "RESOURCE_NOT_FOUND",
            404,
            "조회할 수 없는 자원입니다.",
        )
        return [ResourceRef("recording", transcript["recording_id"])]
    if kind != "report":
        return []
    refs = set()
    for revision in classification_revisions(u, resource_id):
        for source in revision.get("source_refs") or []:
            version_id = source.get("version_id")
            if source.get("kind") == "document":
                version = classification_version(u, version_id)
                require(
                    version is not None,
                    "RESOURCE_NOT_FOUND",
                    404,
                    "조회할 수 없는 자원입니다.",
                )
                refs.add(("document", version["document_id"]))
            elif source.get("kind") in {"transcript", "recording"}:
                refs.add(("transcript", version_id))
    return [ResourceRef(*ref) for ref in sorted(refs)]


def _lock_policy_resource(u: UnitOfWork, resource_type: str, resource_id: str) -> None:
    """Lock a policy owner and its row using the mutation path's order."""
    resource_row(u, resource_type, resource_id, lock=True)
    u.one(
        "classification_policies",
        resource_type=resource_type,
        resource_id=resource_id,
        lock=True,
    )


def lock_policy_input_graph(
    u: UnitOfWork, resource_type: str, resource_id: str
) -> tuple[ResourceRef, ...]:
    """Lock the inherited graph in stable source-before-derived order."""
    edges: dict[tuple[str, str], tuple[ResourceRef, ...]] = {}

    def collect(kind: str, identity: str) -> None:
        key = (kind, identity)
        if key in edges:
            return
        refs = tuple(input_resources(u, kind, identity))
        edges[key] = refs
        for ref in refs:
            collect(ref.resource_type, ref.resource_id)

    collect(resource_type, resource_id)
    inputs = sorted(
        (key for key in edges if key != (resource_type, resource_id)),
        key=lambda key: (key[0], key[1]),
    )
    for kind, identity in inputs:
        _lock_policy_resource(u, kind, identity)

    require(
        all(tuple(input_resources(u, *key)) == refs for key, refs in edges.items()),
        "CLASSIFICATION_CONFLICT",
        409,
    )
    return tuple(ResourceRef(*key) for key in inputs)


def lock_report_policy_graph(
    u: UnitOfWork,
    report_id: str,
    expected_inputs: Sequence[ResourceRef],
) -> None:
    """Lock pinned source lineage and current grants before final report auth."""
    from app.modules.document import classification_version
    from app.modules.report import classification_revisions
    from app.modules.transcription import classification_transcript

    revisions = classification_revisions(u, report_id, live=False)
    signature = _source_ref_signature(revisions)
    version_ids: set[tuple[str, str]] = set()
    for revision in revisions:
        for source in revision.get("source_refs") or []:
            kind = "document" if source["kind"] == "document" else "transcript"
            version_ids.add((kind, source["version_id"]))

    locked_sources = lock_policy_input_graph(u, "report", report_id)
    locked_source_keys = {
        (source.resource_type, source.resource_id) for source in locked_sources
    }
    require(
        {(source.resource_type, source.resource_id) for source in expected_inputs}
        <= locked_source_keys,
        "BACKUP_INVALID",
        422,
        "백업 중 보고서 원본 범위가 변경되었습니다.",
    )

    pinned_file_ids: set[str] = set()
    for kind, version_id in sorted(version_ids):
        version = (
            classification_version(u, version_id, live=False, lock=True)
            if kind == "document"
            else classification_transcript(u, version_id, live=False, lock=True)
        )
        require(version is not None, "CLASSIFICATION_DENIED", 403)
        if kind == "document" and version.get("file_ref_id"):
            pinned_file_ids.add(version["file_ref_id"])

    source_targets = sorted(locked_source_keys)
    for resource_type, resource_id in source_targets:
        file_ids = resource_file_ids(u, resource_type, resource_id)
        pinned_file_ids.update(file_ids)

    grant_targets = {
        (resource_type, resource_id) for resource_type, resource_id in source_targets
    }
    grant_targets.update(("file_ref", file_ref_id) for file_ref_id in pinned_file_ids)

    for resource_type, resource_id in sorted(grant_targets):
        u.rows(
            "resource_grants",
            resource_kind=resource_type,
            resource_id=resource_id,
            live=False,
            lock=True,
        )
    for file_ref_id in sorted(pinned_file_ids):
        ref = u.one("file_refs", id=file_ref_id, live=False, lock=True)
        require(ref is not None, "CLASSIFICATION_DENIED", 403)

    _lock_policy_resource(u, "report", report_id)
    locked_revisions = classification_revisions(u, report_id, live=False, lock=True)
    require(
        _source_ref_signature(locked_revisions) == signature,
        "BACKUP_INVALID",
        422,
        "백업 중 보고서 원본 범위가 변경되었습니다.",
    )
    report_file_ids = resource_file_ids(u, "report", report_id)
    report_grant_targets = {("report", report_id)}
    report_grant_targets.update(
        ("file_ref", file_ref_id) for file_ref_id in report_file_ids
    )
    for resource_type, resource_id in sorted(report_grant_targets):
        u.rows(
            "resource_grants",
            resource_kind=resource_type,
            resource_id=resource_id,
            live=False,
            lock=True,
        )
    for file_ref_id in sorted(report_file_ids):
        u.one("file_refs", id=file_ref_id, live=False, lock=True)
    u.timestamp = u.clock()
    require(
        tuple(input_resources(u, "report", report_id)) == tuple(expected_inputs),
        "BACKUP_INVALID",
        422,
        "백업 중 보고서 원본 범위가 변경되었습니다.",
    )


def _source_ref_signature(revisions: Sequence[dict]) -> tuple:
    signature = []
    for revision in sorted(revisions, key=lambda row: row["id"]):
        sources = revision.get("source_refs") or []
        require(isinstance(sources, list), "CLASSIFICATION_DENIED", 403)
        for source in sources:
            require(
                isinstance(source, dict)
                and source.get("kind") in {"document", "transcript", "recording"}
                and isinstance(source.get("version_id"), str)
                and bool(source["version_id"]),
                "CLASSIFICATION_DENIED",
                403,
            )
        signature.append((revision["id"], sources))
    return tuple(signature)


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


def authorize_report_review_read(
    u: UnitOfWork, actor_id: str, report_id: str
) -> PolicySnapshot:
    """Authorize report-body review while keeping unavailable source links separate."""
    report = resource_row(u, "report", report_id)
    stored = u.one(
        "classification_policies", resource_type="report", resource_id=report_id
    )
    require(stored is not None, "CLASSIFICATION_DENIED", 403)
    baseline = _snapshot("report", report_id, stored)
    require(
        baseline.reassessment_state == "ready",
        "CLASSIFICATION_DENIED",
        403,
    )
    input_refs = _live_report_inputs(u, report_id)
    inputs = [
        effective_policy(u, ref.resource_type, ref.resource_id) for ref in input_refs
    ]
    try:
        policy = merge_policies(
            (baseline, *inputs), resource=ResourceRef("report", report_id)
        )
    except ValueError:
        raise AppError("CLASSIFICATION_DENIED", 403) from None
    policy = replace(
        policy,
        policy_version=baseline.policy_version,
        reassessment_state=(
            "pending"
            if any(item.reassessment_state != "ready" for item in (baseline, *inputs))
            else "ready"
        ),
    )
    require(active_user_by_id(u, actor_id), "CLASSIFICATION_DENIED", 403)
    for ref in input_refs:
        authorize_resource_access(
            u, actor_id, ref.resource_type, ref.resource_id, "read"
        )
    if policy.classification == "L2" or (
        policy.classification == "L3" and report.get("owner_company_id")
    ):
        require_boundary(u, actor_id, report)
    if policy.classification == "L3":
        require(
            has_explicit_read_grant(u, actor_id, "report", report_id),
            "CLASSIFICATION_DENIED",
            403,
        )
    require(authorize_policy(policy, actor_id, "read"), "CLASSIFICATION_DENIED", 403)
    return policy


def _live_report_inputs(u: UnitOfWork, report_id: str) -> tuple[ResourceRef, ...]:
    from app.modules.document import classification_document, classification_version
    from app.modules.report import classification_revisions
    from app.modules.transcription import (
        classification_recording,
        classification_transcript,
    )

    refs = set()
    for revision in classification_revisions(u, report_id):
        source_refs = revision.get("source_refs") or []
        require(isinstance(source_refs, list), "CLASSIFICATION_DENIED", 403)
        for source in source_refs:
            require(
                isinstance(source, dict)
                and source.get("kind") in {"document", "transcript", "recording"}
                and isinstance(source.get("version_id"), str)
                and bool(source["version_id"])
                and bool(source.get("locator"))
                and isinstance(source.get("locator"), str)
                and not set(source)
                - {"kind", "version_id", "locator", "extraction_version"}
                and (
                    source.get("extraction_version") is None
                    or isinstance(source.get("extraction_version"), str)
                ),
                "CLASSIFICATION_DENIED",
                403,
            )
            version_id = source["version_id"]
            try:
                UUID(version_id)
            except ValueError:
                raise AppError("CLASSIFICATION_DENIED", 403) from None
            if source["kind"] == "document":
                version = classification_version(u, version_id, live=False)
                require(version is not None, "CLASSIFICATION_DENIED", 403)
                if _retained_lineage(version, u.timestamp):
                    continue
                document = classification_document(u, version["document_id"])
                require(document is not None, "CLASSIFICATION_DENIED", 403)
                if _retained_lineage(document, u.timestamp):
                    continue
                refs.add(ResourceRef("document", document["id"]))
            else:
                transcript = classification_transcript(u, version_id, live=False)
                require(transcript is not None, "CLASSIFICATION_DENIED", 403)
                if _retained_lineage(transcript, u.timestamp):
                    continue
                recording = classification_recording(u, transcript["recording_id"])
                require(recording is not None, "CLASSIFICATION_DENIED", 403)
                if _retained_lineage(recording, u.timestamp):
                    continue
                refs.add(ResourceRef("transcript", transcript["id"]))
    return tuple(sorted(refs, key=lambda ref: (ref.resource_type, ref.resource_id)))


def _retained_lineage(row: dict, now: datetime) -> bool:
    state = row.get("access_state")
    require(state in {"active", "purged"}, "CLASSIFICATION_DENIED", 403)
    expires_at = row.get("expires_at")
    return state == "purged" or (expires_at is not None and expires_at <= now)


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
        for source in _live_report_inputs(u, policy.resource_id):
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
    *,
    recipient_can_read: Callable[[str], bool] | None = None,
) -> PolicySnapshot:
    """승인 스냅샷·기존 수신 권한을 확인한 호출자가 수신 경계를 재검사한다."""
    from app.modules.auth import active_user_by_id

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
        require_boundary(u, recipient_id, row)
        if row.get("owner_company_id") or recipient_id != row.get("owner_id"):
            require(
                recipient_can_read is not None and recipient_can_read(recipient_id),
                "CLASSIFICATION_DENIED",
                403,
            )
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
    expected_designation_version: int | None = None,
    expected_policy_version: int | None = None,
) -> PolicySnapshot:
    if source_id and scope_type == "company":
        source = u.get("sources", source_id)
        if source["kind"] == "pc" and source["purpose"] == "input":
            from app.modules.settings import require_active_company_pc_input_designation

            designation = require_active_company_pc_input_designation(
                u, updated_by, scope_id, source_id, lock=True
            )
            from app.modules.classification import company_pc_source_default

            default = company_pc_source_default(u, designation["id"])
            require(
                type(expected_designation_version) is int
                and type(expected_policy_version) is int
                and designation["designation_version"] == expected_designation_version
                and default["policy_version"] == expected_policy_version,
                "RESOURCE_NOT_FOUND",
                404,
            )
            return initialize_policy(
                u,
                resource_type,
                resource_id,
                default["classification_default"],
                updated_by,
            )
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
