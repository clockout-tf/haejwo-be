"""검토자 및 후속 업무 담당자 조회와 지정에 공통으로 적용하는 소속 범위."""

import sqlalchemy as sa

from app.core.exceptions import require
from app.platform.database.store import UnitOfWork


def reviewer_companies(u: UnitOfWork, actor: str, company_id: str | None) -> list[str]:
    members = u.table("company_memberships").c
    companies = u.table("companies").c
    query = sa.select(members.company_id).where(
        members.user_id == actor,
        members.active.is_(True),
        companies.id == members.company_id,
        companies.status != "retired",
    )
    if company_id:
        query = query.where(members.company_id == company_id)
    ids = list(u.connection.scalars(query))
    require(not company_id or bool(ids), "RESOURCE_NOT_FOUND", 404)
    return ids


def eligible_people(
    u: UnitOfWork, actor: str, companies: list[str], *, include_self: bool = False
) -> sa.Select:
    users = u.table("users").c
    query = sa.select(users.id, users.nickname).where(users.status == "active")
    if not include_self:
        query = query.where(users.id != actor)
    if companies:
        members = u.table("company_memberships").c
        query = query.where(
            users.id.in_(
                sa.select(members.user_id).where(
                    members.company_id.in_(companies), members.active.is_(True)
                )
            )
        )
    return query


def require_reviewer(
    u: UnitOfWork, actor: str, reviewer: str, company_id: str | None
) -> None:
    query = eligible_people(u, actor, reviewer_companies(u, actor, company_id))
    require(
        u.connection.execute(query.where(u.table("users").c.id == reviewer)).first()
        is not None,
        "RESOURCE_NOT_FOUND",
        404,
    )


def find_reviewers(
    u: UnitOfWork,
    actor: str,
    key: str,
    *,
    company_id: str | None = None,
    team_id: str | None = None,
    excluded: tuple[str, ...] = (),
    exact: bool = False,
    include_self: bool = False,
) -> list[dict[str, str]]:
    companies = reviewer_companies(u, actor, company_id)
    users = u.table("users").c
    query = eligible_people(u, actor, companies, include_self=include_self)
    if exact or not companies:
        query = query.where(users.nickname_key == key)
    else:
        query = query.where(users.nickname_key.contains(key, autoescape=True))
    if excluded:
        query = query.where(users.id.not_in(excluded))
    if team_id and companies:
        team = u.table("org_memberships").c
        team_users = sa.select(team.user_id).where(
            team.org_id == team_id, team.active.is_(True)
        )
        query = query.order_by(users.id.in_(team_users).desc())
    query = query.order_by(
        (users.nickname_key == key).desc(), users.nickname_key, users.id
    ).limit(10)
    return [
        {"user_id": uid, "nickname": name} for uid, name in u.connection.execute(query)
    ]


def require_followup_assignees(
    u: UnitOfWork, actor: str, company_id: str | None, assignees: set[str]
) -> None:
    if not assignees:
        return
    query = eligible_people(
        u, actor, reviewer_companies(u, actor, company_id), include_self=True
    )
    ids = u.connection.scalars(query.where(u.table("users").c.id.in_(assignees)))
    require(set(ids) == assignees, "REQUIRED_FIELDS_UNCONFIRMED", 422)
