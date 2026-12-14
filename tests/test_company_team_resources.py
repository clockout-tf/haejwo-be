"""Company team administration only opens the authorized team resources."""

from uuid import uuid4

from app.modules.auth import begin_withdrawal
from app.modules.reminder import create_request
from app.modules.settings.service import initialize
from app.platform.database.store import UnitOfWork
from tests.test_company_workflows import _create, company_case

__all__ = ["company_case"]


def test_회사_팀_관리자는_단어집과_해당_팀_알림만_관리한다(
    request, monkeypatch, isolated_redis_url
):
    monkeypatch.setenv("REDIS_URL", isolated_redis_url)
    request, users, runtime = request.getfixturevalue("company_case")
    company = _create(request, users["alice"], "팀 범위 시험")["id"]
    base = f"/admin/companies/{company}"
    added = request(
        "alice",
        "PUT",
        f"{base}/members/{users['bob']}",
        json={
            "active": True,
            "is_admin": False,
            "expected_company_revision": 1,
            "expected_member_revision": None,
        },
    )
    assert added.status_code == 200, added.text
    team = request(
        "alice",
        "POST",
        f"{base}/teams",
        json={
            "initial_admin_id": users["bob"],
            "name": "팀 시험",
            "expected_company_revision": 2,
        },
    )
    assert team.status_code == 201, team.text
    team_id = team.json()["data"]["id"]
    team_path = f"/admin/organizations/{team_id}"
    looked_up = request(
        "alice",
        "POST",
        f"{team_path}/members/lookup",
        json={"email": "bob@example.test"},
    )
    assert looked_up.status_code == 200, looked_up.text
    assert looked_up.json()["data"] == {
        "user_id": users["bob"],
        "membership_state": "admin",
        "team_revision": 1,
    }
    other = request(
        "alice",
        "POST",
        f"{team_path}/members/lookup",
        json={"email": "charlie@example.test"},
    )
    assert other.status_code == 200 and other.json()["data"]["user_id"] is None
    assert (
        request(
            "charlie",
            "POST",
            f"{team_path}/members/lookup",
            json={"email": "bob@example.test"},
        ).status_code
        == 404
    )
    assert (
        request(
            "bob",
            "PUT",
            f"{team_path}/members/{users['charlie']}",
            json={
                "expected_revision": 1,
                "expected_state": "absent",
            },
        ).status_code
        == 404
    )

    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        initialize(store, users["bob"])
        company_work = store.add(
            "workflows",
            owner_kind="company",
            owner_company_id=company,
            assignee_user_id=users["bob"],
            start_key=str(uuid4()),
            work_context={"kind": "company", "company_id": company, "org_id": team_id},
        )
        personal_work = store.add(
            "workflows", owner_id=users["bob"], start_key=str(uuid4())
        )
        confirmations = {}
        for name, work in (("team", company_work), ("personal", personal_work)):
            reminder = create_request(
                store, users["bob"], work["id"], "review", str(uuid4())
            )
            confirmations[name] = store.one(
                "confirmation_records", request_id=reminder["id"]
            )["id"]

    dictionary = {"scope": "team", "expected_version_id": None, "entries": []}
    created = request("bob", "POST", f"{team_path}/dictionaries", json=dictionary)
    assert created.status_code == 201, created.text
    assert request("charlie", "GET", f"{team_path}/dictionaries").status_code == 404
    overview = request("bob", "GET", f"{team_path}/confirmations")
    assert overview.status_code == 200, overview.text
    assert [row["id"] for row in overview.json()["data"]["items"]] == [
        confirmations["team"]
    ]
    correction = {"classification": "excluded", "reason": "팀 일정 변경"}
    for name, status in (("personal", 404), ("team", 200)):
        updated = request(
            "bob",
            "POST",
            f"{team_path}/confirmations/{confirmations[name]}/decisions",
            json=correction,
        )
        assert updated.status_code == status, updated.text
    with runtime.engine.begin() as connection:
        begin_withdrawal(UnitOfWork(connection), users["alice"])
    assert request("bob", "GET", f"{team_path}/dictionaries").status_code == 200
    assert (
        request("bob", "POST", f"{team_path}/dictionaries", json=dictionary).status_code
        == 409
    )
    assert (
        request(
            "bob",
            "POST",
            f"{team_path}/confirmations/{confirmations['team']}/decisions",
            json=correction,
        ).status_code
        == 409
    )
