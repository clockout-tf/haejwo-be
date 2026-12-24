"""기대 버전으로 보호하는 등급 변경 요청과 독립 승인."""

from collections.abc import Callable
from dataclasses import asdict, replace
from datetime import timedelta

from app.core.contracts import page
from app.core.exceptions import AppError, require
from app.modules.auth import active_user_by_id, companies
from app.modules.classification.domain import (
    ChangeMode,
    PolicySnapshot,
    ResourceRef,
    merge_policies,
    rank,
)
from app.modules.classification.resources import (
    require_manager,
    require_source_scope,
    resource_row,
)
from app.modules.classification.service import (
    audit_policy,
    effective_policy,
    input_resources,
    lock_policy_input_graph,
    save_policy,
)
from app.platform.database.store import UnitOfWork, uid


def _target(
    u: UnitOfWork, row: dict, current: PolicySnapshot, body: dict
) -> PolicySnapshot:
    grade = body["target_classification"]
    only = body.get("owner_only_read", current.owner_only_read)
    viewer = body.get("sole_viewer_user_id", current.sole_viewer_user_id)
    if not only:
        require(viewer is None, "VALIDATION_ERROR", 422)
    else:
        require(grade == "L3", "VALIDATION_ERROR", 422)
        viewer = viewer or row.get("owner_id")
        require(viewer and active_user_by_id(u, viewer), "VALIDATION_ERROR", 422)
        if row.get("owner_company_id"):
            companies.authorize(u, row["owner_company_id"], viewer)
        else:
            require(viewer == row.get("owner_id"), "CLASSIFICATION_DENIED", 403)
    return replace(
        current,
        classification=grade,
        confirmation_state="confirmed",
        owner_only_read=only,
        sole_viewer_user_id=viewer,
    )


def _stronger(before: PolicySnapshot, after: PolicySnapshot) -> bool:
    return rank(after.classification) > rank(before.classification) or (
        after.owner_only_read
        and (
            not before.owner_only_read
            or after.sole_viewer_user_id != before.sole_viewer_user_id
        )
    )


def _prepare(u: UnitOfWork, actor: str, kind: str, resource_id: str, body: dict):
    require(kind in {"document", "report"}, "VALIDATION_ERROR", 422)
    row = resource_row(u, kind, resource_id, lock=True)
    require_manager(u, actor, row)
    current = effective_policy(u, kind, resource_id)
    require(
        current.policy_version == body["expected_policy_version"],
        "CLASSIFICATION_CONFLICT",
        409,
    )
    target = _target(u, row, current, body)
    if kind == "report":
        # 보고서 정책의 자체 하향과 원본 상속 제한 해제는 허용하지 않는다.
        require(
            rank(target.classification) >= rank(current.classification),
            "CLASSIFICATION_DENIED",
            403,
        )
        for ref in input_resources(u, kind, resource_id):
            inherited = effective_policy(u, ref.resource_type, ref.resource_id)
            require(
                not inherited.owner_only_read
                or (
                    target.owner_only_read
                    and target.sole_viewer_user_id == inherited.sole_viewer_user_id
                ),
                "CLASSIFICATION_DENIED",
                403,
            )
    return current, target


def preview_policy_change(
    u: UnitOfWork,
    actor: str,
    kind: str,
    resource_id: str,
    body: dict,
    *,
    access_loss_counter: Callable[[PolicySnapshot, PolicySnapshot], int],
    change_mode: ChangeMode = "independent_review",
) -> dict:
    current, target = _prepare(u, actor, kind, resource_id, body)
    require(
        change_mode in {"owner_confirmation", "independent_review", "unavailable"},
        "VALIDATION_ERROR",
        422,
    )
    preview_mode = change_mode
    if (
        change_mode == "owner_confirmation"
        and current.owner_only_read
        and not (
            target.owner_only_read
            and target.sole_viewer_user_id == current.sole_viewer_user_id
        )
    ):
        preview_mode = "unavailable"
    affected = set()
    if kind == "document":
        version_ids = {
            v["id"] for v in u.rows("document_versions", document_id=resource_id)
        }
        for revision in u.revision_rows("report_id", "source_refs"):
            if any(
                ref.get("version_id") in version_ids
                for ref in revision.get("source_refs") or []
            ):
                # 관리자가 관리할 수 있는 보고서만 영향 건수에 포함한다.
                try:
                    require_manager(
                        u, actor, resource_row(u, "report", revision["report_id"])
                    )
                except AppError as error:
                    if error.status not in {403, 404}:
                        raise
                else:
                    affected.add(revision["report_id"])
    return {
        "current_classification": current.classification,
        "effective_classification": target.classification,
        "owner_only_read": target.owner_only_read,
        "sole_viewer_user_id": target.sole_viewer_user_id,
        "policy_version": current.policy_version,
        "affected_report_count": len(affected),
        # 기존 grant 목록을 공개하지 않고 실제 현재 열람 가능 사용자만 센다.
        "access_loss_user_count": access_loss_counter(current, target),
        "change_mode": preview_mode,
        "decision_due_at": (
            u.timestamp + timedelta(hours=24)
            if preview_mode == "independent_review"
            else None
        ),
    }


def _request_dto(u: UnitOfWork, row: dict, *, can_decide: bool = False) -> dict:
    policy = effective_policy(u, row["resource_type"], row["resource_id"])
    owner_confirmed = row["status"] == "owner_confirmed"
    return {
        "id": row["id"],
        "resource_type": row["resource_type"],
        "resource_id": row["resource_id"],
        "requested_classification": row["requested_classification"],
        "current_classification": row["previous_policy"]["classification"],
        "effective_classification": policy.classification,
        "status": row["status"],
        "can_decide": can_decide,
        "policy_version": policy.policy_version,
        "decision_due_at": None if owner_confirmed else row["decision_due_at"],
        "effective_at": row["decided_at"]
        if row["status"] in {"approved", "owner_confirmed"}
        else (row["created_at"] if _was_strengthening(row) else None),
    }


def _request_is_decidable(u: UnitOfWork, actor: str, row: dict) -> bool:
    if (
        actor == row["requested_by"]
        or row["status"] != "pending"
        or row["decision_due_at"] <= u.timestamp
    ):
        return False
    policy = effective_policy(u, row["resource_type"], row["resource_id"])
    return policy.policy_version == row["expected_policy_version"]


def _was_strengthening(row: dict) -> bool:
    previous = PolicySnapshot(**row["previous_policy"])
    return _stronger(
        previous,
        replace(
            previous,
            classification=row["requested_classification"],
            owner_only_read=row["requested_owner_only_read"],
            sole_viewer_user_id=row["requested_sole_viewer_user_id"],
        ),
    )


def _rejection_target(
    u: UnitOfWork, request: dict, previous: PolicySnapshot
) -> PolicySnapshot:
    """Undo only the request while retaining its current input restrictions."""
    kind = request["resource_type"]
    resource_id = request["resource_id"]
    inherited = tuple(
        effective_policy(u, ref.resource_type, ref.resource_id)
        for ref in input_resources(u, kind, resource_id)
    )
    if not inherited:
        return previous
    try:
        return merge_policies(
            (previous, *inherited), resource=ResourceRef(kind, resource_id)
        )
    except ValueError:
        raise AppError("CLASSIFICATION_DENIED", 403) from None


def request_policy_change(
    u: UnitOfWork,
    actor: str,
    kind: str,
    resource_id: str,
    body: dict,
    *,
    change_mode_checker: Callable[[], ChangeMode] | None = None,
) -> dict:
    current, target = _prepare(u, actor, kind, resource_id, body)
    require(
        not u.one(
            "classification_requests",
            resource_type=kind,
            resource_id=resource_id,
            status="pending",
        ),
        "CLASSIFICATION_CONFLICT",
        409,
    )
    # 자원 잠금 후 같은 TX에서 권한·소유·업무 맥락을 다시 판정한다.
    change_mode = change_mode_checker() if change_mode_checker else "independent_review"
    require(
        change_mode in {"owner_confirmation", "independent_review", "unavailable"},
        "VALIDATION_ERROR",
        422,
    )
    explicit_confirmation = body.get("owner_confirmation") is True
    require(change_mode != "unavailable", "CLASSIFICATION_DENIED", 403)
    if change_mode == "owner_confirmation":
        require(explicit_confirmation, "VALIDATION_ERROR", 422)
    else:
        require(not explicit_confirmation, "CLASSIFICATION_DENIED", 403)
    owner_confirmed = change_mode == "owner_confirmation"
    if owner_confirmed:
        # 본인 확인도 단독 열람과 입력에서 상속한 제한을 해제하지 않는다.
        require(
            not current.owner_only_read
            or (
                target.owner_only_read
                and target.sole_viewer_user_id == current.sole_viewer_user_id
            ),
            "CLASSIFICATION_DENIED",
            403,
        )
    strengthens = _stronger(current, target)
    active = replace(
        target if strengthens or owner_confirmed else current,
        policy_version=current.policy_version + 1,
    )
    request = u.add(
        "classification_requests",
        resource_type=kind,
        resource_id=resource_id,
        requested_by=actor,
        requested_classification=target.classification,
        requested_owner_only_read=target.owner_only_read,
        requested_sole_viewer_user_id=target.sole_viewer_user_id,
        previous_policy=asdict(current),
        expected_policy_version=active.policy_version,
        status="owner_confirmed" if owner_confirmed else "pending",
        reason=body["reason"],
        decision_due_at=u.timestamp + timedelta(hours=24),
        decided_by=None,
        decision_reason=None,
        decided_at=u.timestamp if owner_confirmed else None,
    )
    save_policy(u, active, actor)
    audit_policy(
        u,
        actor,
        current,
        active,
        "owner_confirmed" if owner_confirmed else "requested",
        request_id=request["id"],
        reason=body["reason"],
    )
    from app.modules.classification.reevaluation import queue_reassessment

    queue_reassessment(u, actor, kind, resource_id)
    return _request_dto(u, request)


def decide_policy_request(
    u: UnitOfWork,
    actor: str,
    request_id: str,
    body: dict,
    *,
    decision_authorizer: Callable[[dict], None] | None = None,
) -> dict:
    request = u.get("classification_requests", request_id, lock=True)
    locked_inputs = lock_policy_input_graph(
        u, request["resource_type"], request["resource_id"]
    )
    row = resource_row(u, request["resource_type"], request["resource_id"], lock=True)
    if request["resource_type"] == "report":
        require(
            set(input_resources(u, "report", request["resource_id"]))
            <= set(locked_inputs),
            "CLASSIFICATION_CONFLICT",
            409,
        )
    require(actor != request["requested_by"], "SELF_APPROVAL", 403)
    if decision_authorizer:
        decision_authorizer(request)
    else:
        # 기본 경로는 회사 관리자 범위에서 독립 승인한다.
        require_manager(u, actor, row)
    current = effective_policy(u, request["resource_type"], request["resource_id"])
    require(
        request["status"] == "pending" and request["decision_due_at"] > u.timestamp,
        "CLASSIFICATION_CONFLICT",
        409,
    )
    require(
        body["expected_policy_version"]
        == current.policy_version
        == request["expected_policy_version"],
        "CLASSIFICATION_CONFLICT",
        409,
    )
    previous = PolicySnapshot(**request["previous_policy"])
    if body["decision"] == "approve":
        target = _target(
            u,
            row,
            current,
            {
                "target_classification": request["requested_classification"],
                "owner_only_read": request["requested_owner_only_read"],
                "sole_viewer_user_id": request["requested_sole_viewer_user_id"],
            },
        )
        status = "approved"
    else:
        target = _rejection_target(u, request, previous)
        status = "rejected"
    target = replace(target, policy_version=current.policy_version + 1)
    save_policy(u, target, actor)
    u.change(
        "classification_requests",
        {"id": request_id},
        status=status,
        decided_by=actor,
        decision_reason=body["reason"],
        decided_at=u.timestamp,
    )
    audit_policy(
        u, actor, current, target, status, request_id=request_id, reason=body["reason"]
    )
    from app.modules.classification.reevaluation import queue_reassessment

    queue_reassessment(u, actor, request["resource_type"], request["resource_id"])
    return _request_dto(u, u.get("classification_requests", request_id))


def replay_request(
    u: UnitOfWork,
    actor: str,
    request_id: str,
    *,
    can_decide_request: Callable[[dict], bool] | None = None,
) -> dict:
    row = u.get("classification_requests", request_id)
    decision_allowed = False
    if can_decide_request:
        decision_allowed = can_decide_request(row)
        require(decision_allowed, "RESOURCE_NOT_FOUND", 404)
    else:
        require_manager(
            u, actor, resource_row(u, row["resource_type"], row["resource_id"])
        )
        decision_allowed = True
    return _request_dto(
        u,
        row,
        can_decide=decision_allowed and _request_is_decidable(u, actor, row),
    )


def list_policy_requests(
    u: UnitOfWork,
    actor: str,
    query: dict,
    *,
    can_decide_request: Callable[[dict], bool] | None = None,
) -> dict:
    visible = []
    for row in u.rows("classification_requests"):
        can_decide = False
        try:
            resource = resource_row(u, row["resource_type"], row["resource_id"])
            if row["requested_by"] == actor:
                require_manager(u, actor, resource)
            elif row["status"] != "pending":
                continue
            elif can_decide_request:
                can_decide = can_decide_request(row)
                if not can_decide:
                    continue
            else:
                require_manager(u, actor, resource)
                can_decide = True
        except AppError as error:
            if error.status not in {403, 404}:
                raise
            continue
        if query.get("status") and query["status"] != row["status"]:
            continue
        visible.append(
            _request_dto(
                u,
                row,
                can_decide=can_decide and _request_is_decidable(u, actor, row),
            )
        )
    visible.sort(key=lambda item: item["id"])
    return page(visible, query)


def get_source_default(
    u: UnitOfWork, source_id: str, scope_type: str, scope_id: str
) -> dict:
    row = u.one(
        "classification_source_defaults",
        source_id=source_id,
        scope_type=scope_type,
        scope_id=scope_id,
    )
    return {
        "source_id": source_id,
        "scope_type": scope_type,
        "scope_id": scope_id,
        "classification_default": row["classification_default"] if row else None,
        "policy_version": row["policy_version"] if row else 1,
    }


def company_pc_source_default(u: UnitOfWork, designation_id: str) -> dict:
    row = u.one("company_pc_input_source_defaults", designation_id=designation_id)
    return {
        "classification_default": row["classification_default"] if row else None,
        "policy_version": row["policy_version"] if row else 1,
    }


def read_company_pc_source_default(
    u: UnitOfWork, actor: str, company_id: str, designation_id: str
) -> dict:
    from app.modules.settings import company_pc_input_source_response

    return company_pc_input_source_response(
        u, actor, company_id, designation_id, lock=True
    )


def set_company_pc_source_default(
    u: UnitOfWork,
    actor: str,
    company_id: str,
    designation_id: str,
    body: dict,
) -> dict:
    from app.modules.settings import (
        company_pc_input_source_designation_context,
        company_pc_input_source_response,
    )

    designation, source = company_pc_input_source_designation_context(
        u,
        actor,
        company_id,
        designation_id,
        manager=True,
        lock=True,
    )
    before = company_pc_source_default(u, designation_id)
    require(
        before["policy_version"] == body["expected_policy_version"],
        "CLASSIFICATION_CONFLICT",
        409,
    )
    if before["classification_default"] == body["classification_default"]:
        return company_pc_input_source_response(
            u, actor, company_id, designation_id, manager=True, lock=True
        )

    after = {
        "classification_default": body["classification_default"],
        "policy_version": before["policy_version"] + 1,
    }
    stored = u.one(
        "company_pc_input_source_defaults",
        designation_id=designation_id,
        lock=True,
    )
    if stored:
        u.change(
            "company_pc_input_source_defaults",
            {"id": stored["id"]},
            **after,
            updated_by=actor,
            updated_at=u.timestamp,
        )
    else:
        u.add(
            "company_pc_input_source_defaults",
            id=uid(),
            designation_id=designation_id,
            **after,
            updated_by=actor,
            updated_at=u.timestamp,
        )
    record_company_pc_source_default_event(
        u, actor, source["id"], designation_id, before, after
    )
    return company_pc_input_source_response(
        u, actor, company_id, designation_id, manager=True, lock=True
    )


def record_company_pc_source_default_event(
    u: UnitOfWork,
    actor: str,
    source_id: str,
    designation_id: str,
    before: dict,
    after: dict,
) -> None:
    u.add(
        "classification_audit_events",
        resource_type="source",
        resource_id=source_id,
        actor_user_id=actor,
        request_id=None,
        event_type="company_pc_source_default_changed",
        policy_version=after["policy_version"],
        before_policy={**before, "designation_id": designation_id},
        after_policy={**after, "designation_id": designation_id},
        reason=None,
        expires_at=u.timestamp + timedelta(days=180),
    )


def record_company_pc_source_designation_event(
    u: UnitOfWork,
    actor: str | None,
    source_id: str,
    designation: dict,
    before: dict | None,
    event_type: str,
) -> None:
    after = {
        "company_id": designation["company_id"],
        "designation_id": designation["id"],
        "status": designation["status"],
        "designation_version": designation["designation_version"],
    }
    u.add(
        "classification_audit_events",
        resource_type="source",
        resource_id=source_id,
        actor_user_id=actor,
        request_id=None,
        event_type=event_type,
        policy_version=designation["designation_version"],
        before_policy=before,
        after_policy=after,
        reason=None,
        expires_at=u.timestamp + timedelta(days=180),
    )


def read_source_default(
    u: UnitOfWork, actor: str, source_id: str, scope_type: str, scope_id: str
) -> dict:
    require_source_scope(u, actor, source_id, scope_type, scope_id)
    return get_source_default(u, source_id, scope_type, scope_id)


def visible_source_defaults(u: UnitOfWork, actor: str, source_id: str) -> list[dict]:
    """현재 사용자에게 관리 권한이 있는 출처 기본값만 노출한다."""
    u.owner("sources", source_id, actor, "user_id")
    result = []
    for row in u.rows("classification_source_defaults", source_id=source_id):
        try:
            require_source_scope(
                u, actor, source_id, row["scope_type"], row["scope_id"]
            )
        except AppError as error:
            if error.status not in {403, 404}:
                raise
            continue
        result.append(
            get_source_default(u, source_id, row["scope_type"], row["scope_id"])
        )
    return result


def set_source_default(
    u: UnitOfWork,
    actor: str,
    source_id: str,
    scope_type: str,
    scope_id: str,
    body: dict,
) -> dict:
    require_source_scope(u, actor, source_id, scope_type, scope_id, write=True)
    filters = {"source_id": source_id, "scope_type": scope_type, "scope_id": scope_id}
    row = u.one("classification_source_defaults", **filters, lock=True)
    before = {
        **filters,
        "classification_default": row["classification_default"] if row else None,
        "policy_version": row["policy_version"] if row else 1,
    }
    require(
        before["policy_version"] == body["expected_policy_version"],
        "CLASSIFICATION_CONFLICT",
        409,
    )
    values = {
        "classification_default": body["classification_default"],
        "policy_version": before["policy_version"] + 1,
        "updated_by": actor,
        "updated_at": u.timestamp,
    }
    if row:
        u.change("classification_source_defaults", {"id": row["id"]}, **values)
    else:
        from sqlalchemy.dialects.postgresql import insert

        table = u.table("classification_source_defaults")
        statement = (
            insert(table)
            .values(id=uid(), **filters, **values)
            .on_conflict_do_nothing(
                index_elements=[table.c.source_id, table.c.scope_type, table.c.scope_id]
            )
            .returning(table.c.id)
        )
        inserted_id = u.connection.execute(statement).scalar_one_or_none()
        require(inserted_id is not None, "CLASSIFICATION_CONFLICT", 409)
    after = get_source_default(u, source_id, scope_type, scope_id)
    u.add(
        "classification_audit_events",
        resource_type="source",
        resource_id=source_id,
        actor_user_id=actor,
        request_id=None,
        event_type="source_default_changed",
        policy_version=after["policy_version"],
        before_policy=before,
        after_policy=after,
        reason=None,
        expires_at=u.timestamp + timedelta(days=180),
    )
    return after
