"""고유 닉네임 설정과 검토자 검색을 HTTP 및 PostgreSQL로 검증한다."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from app.modules.auth import begin_withdrawal
from app.modules.auth.service import csrf, issue_session
from app.modules.lifecycle.purge import withdraw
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


def test_닉네임미설정_비로그인_또는_본인검색은_다른회원정보를돌려주지않는다(nicknames):
    _, _, request = nicknames
    assert request("author", "GET", "/api/v1/me").status_code == 200
    missing = request(
        "author", "GET", "/api/v1/reviewers/lookup", params={"nickname": "사용자"}
    )
    assert_error(missing, 409, "INVALID_STATE")
    anonymous = request(
        "anonymous", "GET", "/api/v1/reviewers/lookup", params={"nickname": "사용자"}
    )
    assert_error(anonymous, 401, "AUTH_REQUIRED")


def test_닉네임변경은_CSRF와_허용된_출처를검사한다(clients):
    app, runtime, ids = clients
    with runtime.engine.begin() as connection:
        token = issue_session(UnitOfWork(connection), ids["author"])
    client = TestClient(app)
    client.cookies.set("haejwo_session", token)
    key = str(uuid4())
    missing = client.put(
        "/api/v1/me/nickname",
        headers={"Origin": "http://testserver", "Idempotency-Key": key},
        json={"nickname": "안전한이름"},
    )
    wrong_origin = client.put(
        "/api/v1/me/nickname",
        headers={
            "Origin": "https://other.example.test",
            "X-CSRF-Token": csrf(runtime.config.session_secret, token),
            "Idempotency-Key": key,
        },
        json={"nickname": "안전한이름"},
    )
    assert missing.status_code == 403
    assert wrong_origin.status_code == 403
    with runtime.engine.begin() as connection:
        assert UnitOfWork(connection).get("users", ids["author"])["nickname"] is None


@pytest.mark.parametrize(
    "value", ["system", "ADMIN", "가씨발나", "공백 이름", "😀abc", "x"]
)
def test_금지되거나_형식에맞지않는닉네임은_등록하지않는다(nicknames, value):
    _, _, request = nicknames
    response = request("author", "PUT", "/api/v1/me/nickname", json={"nickname": value})
    assert response.status_code == 422, response.json()


def test_정규화한같은닉네임을_동시에등록하면_한명만성공한다(nicknames):
    runtime, ids, request = nicknames
    barrier = Barrier(2)

    def register(role):
        barrier.wait(timeout=10)
        return request(
            role,
            "PUT",
            "/api/v1/me/nickname",
            json={"nickname": "BlueCat" if role == "author" else "bluecat"},
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(register, ("author", "outsider")))
    assert sorted(response.status_code for response in responses) == [200, 409]
    rejected = next(response for response in responses if response.status_code == 409)
    assert rejected.json()["error"]["code"] == "INVALID_STATE"
    with runtime.engine.begin() as connection:
        rows = UnitOfWork(connection).rows(
            "users", nickname_key="bluecat", status="active"
        )
        assert len(rows) == 1
        assert rows[0]["id"] in {ids["author"], ids["outsider"]}


def test_한글정규화_운영금지어와_멱등요청을검증한다(nicknames):
    runtime, _, request = nicknames
    runtime.config.nickname_reserved_words = "운영자"
    assert (
        request(
            "author", "PUT", "/api/v1/me/nickname", json={"nickname": "운영자"}
        ).status_code
        == 422
    )
    assert (
        request(
            "author", "PUT", "/api/v1/me/nickname", json={"nickname": "ADMIN"}
        ).status_code
        == 422
    )
    key = str(uuid4())
    body = {"nickname": "가나"}
    first = request("author", "PUT", "/api/v1/me/nickname", key=key, json=body)
    assert first.status_code == 200, first.json()
    assert first.json()["data"]["nickname"] == "가나"
    retry = request("author", "PUT", "/api/v1/me/nickname", key=key, json=body)
    assert retry.status_code == 200
    assert retry.json()["data"] == first.json()["data"]
    changed_body = request(
        "author", "PUT", "/api/v1/me/nickname", key=key, json={"nickname": "다른이름"}
    )
    assert_error(changed_body, 409, "IDEMPOTENCY_CONFLICT")
    assert (
        request(
            "outsider", "PUT", "/api/v1/me/nickname", json={"nickname": "가나"}
        ).status_code
        == 409
    )


def test_탈퇴처리중인닉네임은보호하고_계정삭제완료후_재사용한다(nicknames):
    runtime, ids, request = nicknames
    assert (
        request(
            "author", "PUT", "/api/v1/me/nickname", json={"nickname": "양도대상"}
        ).status_code
        == 200
    )
    with runtime.engine.begin() as connection:
        begin_withdrawal(UnitOfWork(connection), ids["author"])
    assert (
        request(
            "outsider", "PUT", "/api/v1/me/nickname", json={"nickname": "양도대상"}
        ).status_code
        == 409
    )
    assert (
        request(
            "outsider", "PUT", "/api/v1/me/nickname", json={"nickname": "찾는이"}
        ).status_code
        == 200
    )
    assert (
        request(
            "outsider",
            "GET",
            "/api/v1/reviewers/lookup",
            params={"nickname": "양도대상"},
        ).status_code
        == 404
    )
    with runtime.engine.begin() as connection:
        withdraw(UnitOfWork(connection), runtime, ids["author"])
    result = request(
        "outsider", "PUT", "/api/v1/me/nickname", json={"nickname": "양도대상"}
    )
    assert result.status_code == 200, result.json()


def test_탈퇴처리중인닉네임은_DB에서도_다른계정에중복할당할수없다(nicknames):
    runtime, ids, request = nicknames
    response = request(
        "author", "PUT", "/api/v1/me/nickname", json={"nickname": "보호대상"}
    )
    assert response.status_code == 200, response.json()
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        begin_withdrawal(u, ids["author"])
        with pytest.raises(IntegrityError), connection.begin_nested():
            u.change(
                "users",
                {"id": ids["outsider"]},
                nickname="보호대상",
                nickname_key="보호대상",
            )


def test_이후닉네임을변경해도_이전멱등요청은_원래응답을반환한다(nicknames):
    _, _, request = nicknames
    key = str(uuid4())
    original = {"nickname": "첫이름"}
    first = request("author", "PUT", "/api/v1/me/nickname", key=key, json=original)
    assert first.status_code == 200, first.json()
    changed = request(
        "author", "PUT", "/api/v1/me/nickname", json={"nickname": "새이름"}
    )
    assert changed.status_code == 200, changed.json()
    replay = request("author", "PUT", "/api/v1/me/nickname", key=key, json=original)
    assert replay.status_code == 200, replay.json()
    assert replay.json()["data"] == first.json()["data"]
    assert request("author", "GET", "/api/v1/me/nickname").json()["data"] == {
        "nickname": "새이름"
    }
