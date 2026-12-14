"""Company-scoped team administration. Personal records retain their original owner."""

from datetime import timedelta

from app.core.contracts import page
from app.core.exceptions import require
from app.modules.auth import companies
from app.modules.auth.service import active_user_by_id
from app.platform.database.maintenance import record_minimum_audit
from app.platform.database.store import UnitOfWork

MUTATIONS = {
    "createCompanyTeam",
    "attachCompanyTeam",
    "setCompanyTeamMembership",
    "retireCompanyTeam",
}


def _company(u: UnitOfWork, actor: str, path: dict, body: dict) -> dict:
    company, _ = companies.authorize(
        u, path["company_id"], actor, admin=True, write=True
    )
    companies.check_revision(company, body["expected_company_revision"])
    return company


def _active_member(u: UnitOfWork, company_id: str, user_id: str) -> None:
    member = companies.membership(u, company_id, user_id)
    require(
        member and member["active"] and active_user_by_id(u, user_id),
        "RESOURCE_NOT_FOUND",
        404,
    )


def _record_change(u: UnitOfWork, company: dict, action: str, users: set[str]) -> None:
    companies.bump_revision(u, company, permissions_changed=True)
    record_minimum_audit(u, action, "succeeded")
    u.bump(*sorted(users))


def affected_users(
    u: UnitOfWork, operation: str, actor: str, body: dict, path: dict
) -> set[str]:
    if operation == "createCompanyTeam":
        return {actor, body["initial_admin_id"]}
    if operation == "setCompanyTeamMembership":
        return {actor, path["user_id"]}
    companies.authorize(u, path["company_id"], actor, admin=True)
    team_id = body["org_id"] if operation == "attachCompanyTeam" else path["org_id"]
    team = u.one("organizations", id=team_id)
    require(team is not None, "RESOURCE_NOT_FOUND", 404)
    if team["company_id"] != path["company_id"]:
        require(
            operation == "attachCompanyTeam" and team["company_id"] is None,
            "RESOURCE_NOT_FOUND",
            404,
        )
        require(
            u.one(
                "org_memberships",
                org_id=team_id,
                user_id=actor,
                active=True,
                is_admin=True,
            ),
            "RESOURCE_NOT_FOUND",
            404,
        )
    return {actor} | {
        m["user_id"] for m in u.rows("org_memberships", org_id=team_id, active=True)
    }


def result(u: UnitOfWork, company_id: str, team_id: str) -> dict:
    team = u.one("organizations", id=team_id, company_id=company_id)
    require(team is not None, "RESOURCE_NOT_FOUND", 404)
    return companies.team_dto(team)


def list_teams(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: object
) -> dict:
    company, _ = companies.authorize(u, path["company_id"], actor, admin=True)
    teams = sorted(
        u.rows("organizations", company_id=company["id"]), key=lambda t: t["id"]
    )
    return page([companies.team_dto(team) for team in teams], query)


def create_team(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: object
) -> dict:
    company = _company(u, actor, path, body)
    admin_id = body["initial_admin_id"]
    _active_member(u, company["id"], admin_id)
    name = body["name"].strip()
    require(name, "VALIDATION_ERROR", 422)
    team = u.add("organizations", company_id=company["id"], name=name, revision=1)
    u.add(
        "org_memberships",
        org_id=team["id"],
        user_id=admin_id,
        active=True,
        is_admin=True,
    )
    _record_change(u, company, "company_team_created", {actor, admin_id})
    return companies.team_dto(team)


def attach_team(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: object
) -> dict:
    company = _company(u, actor, path, body)
    team = u.one(
        "organizations", id=body["org_id"], company_id=None, retired_at=None, lock=True
    )
    require(team is not None, "RESOURCE_NOT_FOUND", 404)
    require(
        u.one(
            "org_memberships",
            org_id=team["id"],
            user_id=actor,
            active=True,
            is_admin=True,
        ),
        "RESOURCE_NOT_FOUND",
        404,
    )
    companies.check_revision(team, body["expected_org_revision"])
    members = {
        m["user_id"] for m in u.rows("org_memberships", org_id=team["id"], active=True)
    }
    require(members <= set(query["_locked_user_ids"]), "REVISION_CONFLICT")
    for user_id in members:
        _active_member(u, company["id"], user_id)
    u.change(
        "organizations",
        {"id": team["id"]},
        company_id=company["id"],
        revision=team["revision"] + 1,
    )
    _record_change(u, company, "company_team_attached", members | {actor})
    return result(u, company["id"], team["id"])


def set_member(
    u: UnitOfWork, actor: str, body: dict, path: dict, query: dict, app: object
) -> dict:
    company = _company(u, actor, path, body)
    team = companies.team_for_company(u, company["id"], path["org_id"], lock=True)
    companies.check_revision(team, body["expected_org_revision"])
    user_id = path["user_id"]
    member = u.one("org_memberships", org_id=team["id"], user_id=user_id, lock=True)
    current = (bool(member and member["active"]), bool(member and member["is_admin"]))
    require(
        current == (body["expected_active"], body["expected_is_admin"]),
        "REVISION_CONFLICT",
    )
    active, is_admin = body["active"], body["is_admin"]
    require(active or not is_admin, "VALIDATION_ERROR", 422)
    if active:
        _active_member(u, company["id"], user_id)
    if current == (active, is_admin):
        return companies.team_dto(team)
    if member:
        u.change(
            "org_memberships", {"id": member["id"]}, active=active, is_admin=is_admin
        )
    else:
        u.add(
            "org_memberships",
            org_id=team["id"],
            user_id=user_id,
            active=active,
            is_admin=is_admin,
        )
    u.change("organizations", {"id": team["id"]}, revision=team["revision"] + 1)
    _record_change(u, company, "company_team_membership_changed", {actor, user_id})
    return result(u, company["id"], team["id"])


def retire_team(u: UnitOfWork, actor: str, body: dict, path: dict, query: dict) -> dict:
    company = _company(u, actor, path, body)
    team = companies.team_for_company(u, company["id"], path["org_id"], lock=True)
    companies.check_revision(team, body["expected_org_revision"])
    users = {
        m["user_id"] for m in u.rows("org_memberships", org_id=team["id"], active=True)
    }
    require(users <= set(query["_locked_user_ids"]), "REVISION_CONFLICT")
    u.change("org_memberships", {"org_id": team["id"]}, active=False, is_admin=False)
    u.change(
        "organizations",
        {"id": team["id"]},
        retired_at=u.timestamp,
        purge_due_at=u.timestamp + timedelta(days=90),
        revision=team["revision"] + 1,
    )
    _record_change(u, company, "company_team_retired", users | {actor})
    return u.get("organizations", team["id"])
