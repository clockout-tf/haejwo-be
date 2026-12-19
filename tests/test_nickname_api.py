"""고유 닉네임 설정과 검토자 검색을 HTTP 및 PostgreSQL로 검증한다."""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.modules.auth.service import csrf, issue_session
from app.platform.database.store import UnitOfWork
from tests.api_contract_checks import assert_error

pytest_plugins = ("tests.test_security_boundaries",)


@pytest.fixture
def nicknames(clients):
    app, runtime, ids = clients
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        tokens = {role: issue_session(u, ids[role]) for role in ("author", "outsider")}

    def request(role, method, path, *, key=None, **kwargs):
        client = TestClient(app)
        token = tokens.get(role)
        if token:
            client.cookies.set("haejwo_session", token)
        headers = {"Origin": "http://testserver"}
        if method != "GET":
            headers.update(
                {
                    "X-CSRF-Token": csrf(runtime.config.session_secret, token),
                    "Idempotency-Key": key or str(uuid4()),
                }
            )
        return client.request(method, path, headers=headers, **kwargs)

    return runtime, ids, request


def test_닉네임을정확검색하고_이름을변경해도_기존검토배정의UUID를유지한다(nicknames):
    runtime, ids, request = nicknames
    assert request("author", "GET", "/api/v1/me/nickname").json()["data"] == {
        "nickname": None
    }
    created = request(
        "author", "PUT", "/api/v1/me/nickname", json={"nickname": "  하늘_01  "}
    )
    assert created.status_code == 200, created.json()
    assert created.json()["data"]["nickname"] == "하늘_01"
    assert (
        request(
            "outsider", "PUT", "/api/v1/me/nickname", json={"nickname": "찾는이"}
        ).status_code
        == 200
    )
    found = request(
        "outsider", "GET", "/api/v1/reviewers/lookup", params={"nickname": "하늘_01"}
    )
    assert found.status_code == 200, found.json()
    assert found.json()["data"] == {"user_id": ids["author"], "nickname": "하늘_01"}
    assert_error(
        request(
            "author", "GET", "/api/v1/reviewers/lookup", params={"nickname": "하늘_01"}
        ),
        404,
        "RESOURCE_NOT_FOUND",
    )
    assert_error(
        request(
            "outsider", "GET", "/api/v1/reviewers/lookup", params={"nickname": "하늘"}
        ),
        404,
        "RESOURCE_NOT_FOUND",
    )
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        workflow = u.add("workflows", owner_id=ids["outsider"], start_key=str(uuid4()))
        u.add(
            "review_assignments",
            workflow_id=workflow["id"],
            reviewer_id=ids["author"],
            assigned_by=ids["outsider"],
            assigned_at=u.timestamp,
        )
    changed = request(
        "author", "PUT", "/api/v1/me/nickname", json={"nickname": "새이름"}
    )
    assert changed.status_code == 200, changed.json()
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert (
            u.one("review_assignments", workflow_id=workflow["id"])["reviewer_id"]
            == ids["author"]
        )
    assert_error(
        request(
            "outsider",
            "GET",
            "/api/v1/reviewers/lookup",
            params={"nickname": "하늘_01"},
        ),
        404,
        "RESOURCE_NOT_FOUND",
    )
    assert (
        request(
            "outsider", "GET", "/api/v1/reviewers/lookup", params={"nickname": "새이름"}
        ).json()["data"]["user_id"]
        == ids["author"]
    )


def test_형식이잘못된_검토자닉네임검색은_한도를소모하지않는다(nicknames):
    runtime, _, request = nicknames
    runtime.config.member_lookup_per_minute_limit = 1
    runtime.config.member_lookup_per_day_limit = 100
    assert (
        request(
            "author", "PUT", "/api/v1/me/nickname", json={"nickname": "찾을사람"}
        ).status_code
        == 200
    )
    assert (
        request(
            "outsider", "PUT", "/api/v1/me/nickname", json={"nickname": "조회자"}
        ).status_code
        == 200
    )

    invalid = request(
        "outsider",
        "GET",
        "/api/v1/reviewers/lookup",
        params={"nickname": "잘못된!닉네임"},
    )
    valid = request(
        "outsider",
        "GET",
        "/api/v1/reviewers/lookup",
        params={"nickname": "찾을사람"},
    )

    assert_error(invalid, 422, "VALIDATION_ERROR")
    assert valid.status_code == 200, valid.json()


def test_미소속사용자는_정확검색할수있지만_검색만으로_검토권한을얻지않는다(
    nicknames,
):
    runtime, ids, request = nicknames
    created = request(
        "author", "PUT", "/api/v1/me/nickname", json={"nickname": "독립검토자"}
    )
    assert created.status_code == 200
    requester_nickname = request(
        "outsider", "PUT", "/api/v1/me/nickname", json={"nickname": "검색요청자"}
    )
    assert requester_nickname.status_code == 200

    found = request(
        "outsider",
        "GET",
        "/api/v1/reviewers/lookup",
        params={"nickname": "독립검토자"},
    )

    assert found.status_code == 200, found.json()
    assert found.json()["data"]["user_id"] == ids["author"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.rows("review_assignments", reviewer_id=ids["author"]) == []
        assert u.rows("resource_grants", user_id=ids["outsider"]) == []


def test_company_reviewer_scope(nicknames):
    from app.core.exceptions import AppError
    from app.modules.auth import companies, require_followup_assignees, require_reviewer

    runtime, ids, request = nicknames
    for role, nickname in (("author", "회계_김"), ("outsider", "회계_이")):
        assert (
            request(
                role, "PUT", "/api/v1/me/nickname", json={"nickname": nickname}
            ).status_code
            == 200
        )

    def search(name):
        response = request(
            "author", "GET", "/api/v1/reviewers/search", params={"nickname": name}
        )
        assert response.status_code == 200, response.text
        return response.json()["data"]["items"]

    assert search("회계") == []
    assert search("회계_이") == [{"nickname": "회계_이", "user_id": ids["outsider"]}]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        company = companies.create(u, "회사 A", ids["author"], 1000000)
        companies.create(u, "회사 B", ids["outsider"], 1000000)
        require_followup_assignees(u, ids["author"], company["id"], {ids["author"]})
        with pytest.raises(AppError):
            require_followup_assignees(
                u, ids["author"], company["id"], {ids["author"], ids["outsider"]}
            )
        with pytest.raises(AppError):
            require_reviewer(u, ids["author"], ids["outsider"], None)
    assert search("회계_이") == []
    assert (
        request(
            "author", "GET", "/api/v1/reviewers/lookup", params={"nickname": "회계_이"}
        ).status_code
        == 404
    )
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        membership = u.add(
            "company_memberships",
            company_id=company["id"],
            user_id=ids["outsider"],
            active=True,
            is_admin=False,
            revision=1,
        )
        require_reviewer(u, ids["author"], ids["outsider"], None)
        require_followup_assignees(
            u, ids["author"], company["id"], {ids["author"], ids["outsider"]}
        )
    assert search("계_") == [{"nickname": "회계_이", "user_id": ids["outsider"]}]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change("company_memberships", {"id": membership["id"]}, active=False)
        with pytest.raises(AppError):
            require_reviewer(u, ids["author"], ids["outsider"], company["id"])
    assert search("회계") == []


def test_reviewer_team_priority_and_limit(nicknames):
    from app.modules.auth import companies

    runtime, ids, request = nicknames
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change("users", {"id": ids["author"]}, nickname="팀장", nickname_key="팀장")
        company = companies.create(u, "검색 회사", ids["author"], 1000000)
        team = u.add("organizations", name="A팀", company_id=company["id"], revision=1)
        u.add(
            "org_memberships",
            org_id=team["id"],
            user_id=ids["author"],
            active=True,
            is_admin=True,
        )
        for i in range(12):
            name = f"담당자{i:02d}"
            person = u.add(
                "users",
                google_sub=f"team-{i}",
                email=f"team{i}@example.test",
                display_name=name,
                nickname=name,
                nickname_key=name,
                status="active",
                state_version=1,
            )
            u.add(
                "company_memberships",
                company_id=company["id"],
                user_id=person["id"],
                active=True,
                is_admin=False,
                revision=1,
            )
        u.add(
            "org_memberships",
            org_id=team["id"],
            user_id=person["id"],
            active=True,
            is_admin=False,
        )
    response = request(
        "author",
        "GET",
        "/api/v1/reviewers/search",
        params={"nickname": "당자", "company_id": company["id"], "org_id": team["id"]},
    )
    assert response.status_code == 200, response.text
    items = response.json()["data"]["items"]
    assert len(items) == 10
    assert items[0] == {"nickname": "담당자11", "user_id": person["id"]}
    assert items[1]["nickname"] == "담당자00"
