"""정책 변경으로 읽기 권한을 잃는 사용자 수를 계산한다."""

from collections.abc import Callable

from app.core.exceptions import AppError
from app.modules.auth import active_user_by_id
from app.modules.classification.domain import PolicySnapshot
from app.modules.classification.resources import resource_file_ids, resource_row
from app.platform.database.store import UnitOfWork


def _candidate_users(u: UnitOfWork, policy: PolicySnapshot) -> set[str]:
    row = resource_row(u, policy.resource_type, policy.resource_id)
    candidates = {row.get("owner_id"), row.get("created_by")}
    company_id = row.get("owner_company_id")
    if company_id:
        candidates.update(
            member["user_id"]
            for member in u.rows(
                "company_memberships", company_id=company_id, active=True
            )
        )

    grant_targets = {(policy.resource_type, policy.resource_id)}
    grant_targets.update(
        ("file_ref", file_id)
        for file_id in resource_file_ids(u, policy.resource_type, policy.resource_id)
    )
    for resource_kind, resource_id in grant_targets:
        candidates.update(
            grant["user_id"]
            for grant in u.rows(
                "resource_grants",
                resource_kind=resource_kind,
                resource_id=resource_id,
            )
            if grant["revoked_at"] is None and grant["valid_until"] > u.timestamp
        )

    return {
        user_id for user_id in candidates if user_id and active_user_by_id(u, user_id)
    }


def access_loss_user_count(
    u: UnitOfWork,
    before: PolicySnapshot,
    after: PolicySnapshot,
    *,
    can_read_resource: Callable[[str, PolicySnapshot], bool],
) -> int:
    """공개 ACL 판정으로 읽기 권한을 잃는 사용자 수만 반환한다."""
    if (before.resource_type, before.resource_id) != (
        after.resource_type,
        after.resource_id,
    ):
        raise ValueError("비교 정책은 같은 자원을 가리켜야 합니다.")

    losses = 0
    for actor in _candidate_users(u, before):
        try:
            allowed_before = can_read_resource(actor, before)
        except AppError as error:
            if error.status in {403, 404}:
                continue
            raise
        if not allowed_before:
            continue
        try:
            allowed_after = can_read_resource(actor, after)
        except AppError as error:
            if error.status in {403, 404}:
                losses += 1
                continue
            raise
        if not allowed_after:
            losses += 1
    return losses
