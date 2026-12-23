"""회사와 팀의 소속 관계 및 회사 범위 인가."""

from collections.abc import Callable

from app.core.contracts import dto, page
from app.core.exceptions import require
from app.modules.auth.service import (
    active_user_by_id,
    service_lookup_email,
)
from app.platform.database.maintenance import record_minimum_audit
from app.platform.database.store import UnitOfWork
from app.platform.storage.company_grants import revoke_member
from app.platform.storage.files import (
    initialize_company_usage,
    release_company_actor_reservations,
)


def membership(
    u: UnitOfWork, company_id: str, user_id: str, *, lock: bool = False
) -> dict | None:
    return u.one(
        "company_memberships", company_id=company_id, user_id=user_id, lock=lock
    )


def authorize(
    u: UnitOfWork,
    company_id: str,
    actor: str,
    *,
    admin: bool = False,
    write: bool = False,
) -> tuple[dict, dict]:
    company = u.get("companies", company_id, lock=write)
    member = membership(u, company_id, actor)
    require(
        company["status"] != "retired" and member and member["active"],
        "RESOURCE_NOT_FOUND",
        404,
    )
    if admin:
        require(member["is_admin"], "ACCESS_DENIED", 403)
    if write or admin:
        require(company["status"] == "active")
    return company, member


def company_dto(company: dict) -> dict:
    return dto("Company", company)


def member_dto(u: UnitOfWork, member: dict) -> dict:
    user = active_user_by_id(u, member["user_id"])
    return dto(
        "CompanyMember", member, display_name=user["display_name"] if user else None
    )


def team_dto(team: dict) -> dict:
    return dto(
        "CompanyTeam", team, status="retired" if team["retired_at"] else "active"
    )


def team_for_company(
    u: UnitOfWork, company_id: str, org_id: str, *, lock=False
) -> dict:
    team = u.one("organizations", id=org_id, company_id=company_id, lock=lock)
    require(team is not None and team["retired_at"] is None, "RESOURCE_NOT_FOUND", 404)
    return team


def require_team_member(
    u: UnitOfWork, org_id: str, actor: str, *, company_id: str | None = None
) -> None:
    team = u.one("organizations", id=org_id, company_id=company_id, retired_at=None)
    require(
        team is not None
        and u.one("org_memberships", org_id=org_id, user_id=actor, active=True),
        "RESOURCE_NOT_FOUND",
        404,
    )


def active_company_authorization_matches(
    u: UnitOfWork,
    company_id: str,
    actor: str,
    revision: int,
    *,
    lock: bool,
    admin: bool = False,
) -> bool:
    company = u.one("companies", id=company_id, status="active", lock=lock)
    member = membership(u, company_id, actor) if company else None
    return bool(
        company
        and company["authz_revision"] == revision
        and member
        and member["active"]
        and (not admin or member["is_admin"])
    )


def company_authorization_revision(u: UnitOfWork, company_id: str) -> int:
    return u.get("companies", company_id)["authz_revision"]


def lock_purge_company(
    u: UnitOfWork, company_id: str, *, asset_purge: bool = False
) -> dict:
    company = u.get("companies", company_id, lock=True)
    require(
        asset_purge
        or (company["status"] == "retired" and company["purge_due_at"] <= u.timestamp)
    )
    return company


def remove_company_memberships(u: UnitOfWork, company_id: str) -> None:
    u.remove("company_memberships", company_id=company_id)


def my_companies(u: UnitOfWork, actor: str, query: dict) -> dict:
    visible = []
    for member in u.rows("company_memberships", user_id=actor, active=True):
        company = u.get("companies", member["company_id"])
        if company["status"] != "retired":
            visible.append((company, member))
    visible.sort(key=lambda item: item[0]["id"])
    members_page = page([member for _, member in visible], query, key="company_id")
    by_id = {company["id"]: company for company, _ in visible}
    items = []
    for member in members_page["items"]:
        company_id = member["company_id"]
        teams = [
            team_dto(team)
            for team in u.rows("organizations", company_id=company_id, retired_at=None)
            if u.one("org_memberships", org_id=team["id"], user_id=actor, active=True)
        ]
        items.append(
            {
                "company": company_dto(by_id[company_id]),
                "membership": member_dto(u, member),
                "teams": sorted(teams, key=lambda team: team["id"]),
            }
        )
    return {**members_page, "items": items}


def create(u: UnitOfWork, name: str, initial_admin_id: str, quota_bytes: int) -> dict:
    require(name.strip(), "VALIDATION_ERROR", 422)
    require(active_user_by_id(u, initial_admin_id), "RESOURCE_NOT_FOUND", 404)
    company = u.add(
        "companies",
        name=name.strip(),
        revision=1,
        authz_revision=1,
        status="active",
        quota_bytes=quota_bytes,
    )
    u.add(
        "company_memberships",
        company_id=company["id"],
        user_id=initial_admin_id,
        active=True,
        is_admin=True,
        revision=1,
    )
    initialize_company_usage(u, company["id"])
    u.bump(initial_admin_id)
    return company


def bump_revision(
    u: UnitOfWork, company: dict, *, permissions_changed: bool = False, **changes
) -> None:
    if permissions_changed:
        changes["authz_revision"] = company["authz_revision"] + 1
    u.change(
        "companies", {"id": company["id"]}, revision=company["revision"] + 1, **changes
    )


def check_revision(company: dict, expected: int) -> None:
    require(company["revision"] == expected, "REVISION_CONFLICT")


def members(
    u: UnitOfWork, company_id: str, query: dict, *, max_limit: int = 100
) -> dict:
    limit = int(query.get("limit", 20))
    require(1 <= limit <= max_limit, "VALIDATION_ERROR", 422)
    window = u.company_member_window(company_id, query.get("cursor"), limit)
    result = page(window, query, key="user_id", max_limit=max_limit)
    names = u.active_user_names([member["user_id"] for member in result["items"]])
    result["items"] = [
        dto("CompanyMember", member, display_name=names.get(member["user_id"]))
        for member in result["items"]
    ]
    return result


def lookup_member(u: UnitOfWork, company_id: str, email: str) -> dict:
    matches = service_lookup_email(u, email.strip().casefold())
    require(len(matches) <= 1, "VALIDATION_ERROR", 422)
    user_id = matches[0]["id"] if matches else None
    found = membership(u, company_id, user_id) if user_id else None
    return {"user_id": user_id, "membership": member_dto(u, found) if found else None}


def active_admins(u: UnitOfWork, company_id: str) -> set[str]:
    return {
        member["user_id"]
        for member in u.rows(
            "company_memberships", company_id=company_id, active=True, is_admin=True
        )
        if active_user_by_id(u, member["user_id"])
    }


def revoke_team_memberships(u: UnitOfWork, company_id: str, user_id: str) -> None:
    for team in sorted(
        u.rows("organizations", company_id=company_id, retired_at=None),
        key=lambda row: row["id"],
    ):
        member = u.one(
            "org_memberships", org_id=team["id"], user_id=user_id, active=True
        )
        if member:
            locked = u.get("organizations", team["id"], lock=True)
            u.change(
                "org_memberships", {"id": member["id"]}, active=False, is_admin=False
            )
            u.change(
                "organizations", {"id": team["id"]}, revision=locked["revision"] + 1
            )


def set_membership(
    u: UnitOfWork,
    company: dict,
    user_id: str,
    body: dict,
    *,
    on_departure: Callable[[UnitOfWork, str, str], None],
) -> dict:
    check_revision(company, body["expected_company_revision"])
    require(company["status"] == "active")
    require(active_user_by_id(u, user_id), "RESOURCE_NOT_FOUND", 404)
    current = membership(u, company["id"], user_id, lock=True)
    require(
        (current["revision"] if current else None) == body["expected_member_revision"],
        "REVISION_CONFLICT",
    )
    active, is_admin = body["active"], body["is_admin"]
    require(active or not is_admin, "VALIDATION_ERROR", 422)
    if current and (current["active"], current["is_admin"]) == (active, is_admin):
        return member_dto(u, current)
    if current and current["is_admin"] and not is_admin:
        require(active_admins(u, company["id"]) - {user_id}, "INVALID_STATE")
    values = {"active": active, "is_admin": is_admin}
    if current:
        u.change(
            "company_memberships",
            {"id": current["id"]},
            revision=current["revision"] + 1,
            **values,
        )
    else:
        require(active, "INVALID_STATE")
        u.add(
            "company_memberships",
            company_id=company["id"],
            user_id=user_id,
            revision=1,
            **values,
        )
    if not active:
        revoke_team_memberships(u, company["id"], user_id)
        on_departure(u, company["id"], user_id)
        revoke_member(u, company["id"], user_id)
    if not active or (current and current["is_admin"] and not is_admin):
        release_company_actor_reservations(u, company["id"], user_id)
    bump_revision(u, company, permissions_changed=True)
    u.bump(user_id)
    record_minimum_audit(u, "company_membership_change", "succeeded")
    return member_dto(u, membership(u, company["id"], user_id))


def recover_admin(u: UnitOfWork, company: dict, user_id: str, expected: int) -> dict:
    check_revision(company, expected)
    require(company["status"] == "admin_vacant")
    member = membership(u, company["id"], user_id, lock=True)
    require(
        member and member["active"] and active_user_by_id(u, user_id),
        "RESOURCE_NOT_FOUND",
        404,
    )
    u.change(
        "company_memberships",
        {"id": member["id"]},
        is_admin=True,
        revision=member["revision"] + 1,
    )
    bump_revision(u, company, permissions_changed=True, status="active")
    u.bump(user_id)
    return company_dto(u.get("companies", company["id"]))


def withdraw_user(u: UnitOfWork, actor: str) -> list[str]:
    """개인 계정 삭제와 회사 멤버십 해제를 같은 사용자 잠금에서 수행한다."""
    memberships = sorted(
        u.rows("company_memberships", user_id=actor), key=lambda row: row["company_id"]
    )
    departed = []
    for member in memberships:
        company = u.get("companies", member["company_id"], lock=True)
        if member["active"] and company["status"] != "retired":
            revoke_team_memberships(u, company["id"], actor)
            revoke_member(u, company["id"], actor)
            release_company_actor_reservations(u, company["id"], actor)
            vacant = member["is_admin"] and not (
                active_admins(u, company["id"]) - {actor}
            )
            bump_revision(
                u,
                company,
                permissions_changed=True,
                status="admin_vacant" if vacant else company["status"],
            )
            departed.append(company["id"])
        u.remove("company_memberships", id=member["id"])
    return departed


def company_workflow_scopes(u: UnitOfWork, actor: str) -> dict[str, bool]:
    companies = {}
    for member in u.rows("company_memberships", user_id=actor, active=True):
        company = u.get("companies", member["company_id"])
        if company["status"] != "retired":
            companies[company["id"]] = member["is_admin"]
    return companies
