"""기한이 지난 기밀 정책 변경 요청을 만료 처리한다."""

from app.modules.auth import companies
from app.modules.classification.resources import resource_row
from app.modules.classification.service import audit_policy, effective_policy
from app.platform.database.store import UnitOfWork


def expire_requests(u: UnitOfWork) -> list[str]:
    """기한이 지난 요청을 만료하고 알림용 사용자 버전을 갱신한다."""
    expired_ids = []
    requests = u.rows("classification_requests", status="pending", lock=True)
    for request in requests:
        if request["decision_due_at"] > u.timestamp:
            continue

        row = resource_row(
            u, request["resource_type"], request["resource_id"], lock=True
        )
        policy = effective_policy(u, request["resource_type"], request["resource_id"])
        u.change(
            "classification_requests",
            {"id": request["id"]},
            status="expired",
            decided_at=u.timestamp,
        )
        audit_policy(
            u,
            None,
            policy,
            policy,
            "expired",
            request_id=request["id"],
            reason="정책 변경 요청 기한 만료",
        )

        users = {request["requested_by"]}
        company_id = row.get("owner_company_id")
        if company_id:
            users.update(companies.active_admins(u, company_id))
        u.bump(*users)
        expired_ids.append(request["id"])

    return expired_ids
