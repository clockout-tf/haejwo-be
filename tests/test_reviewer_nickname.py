from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from app.core.exceptions import AppError
from app.modules.auth.nickname import get_nickname, lookup_reviewer, set_nickname
from app.platform.database.store import UnitOfWork

pytest_plugins = ("tests.test_security_boundaries",)


def test_기존계정_정확검색_형식_중복_자기지정(clients):
    _, runtime, ids = clients
    author, reviewer = ids["author"], ids["reviewer"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert get_nickname(u, author) == {"nickname": None}
        for name in ["a", "Admin", "씨발욕설", "no spaces"]:
            with pytest.raises(AppError) as caught:
                set_nickname(u, author, {"nickname": name}, {}, {}, runtime)
            assert caught.value.status == 422
        set_nickname(u, reviewer, {"nickname": "  검토_A  "}, {}, {}, runtime)
        assert lookup_reviewer(u, author, {}, {}, {"nickname": "검토_a"}, runtime) == {
            "nickname": "검토_A",
            "user_id": reviewer,
        }
        for actor, name in [(author, "검토"), (reviewer, "검토_A")]:
            with pytest.raises(AppError) as caught:
                lookup_reviewer(u, actor, {}, {}, {"nickname": name}, runtime)
            assert caught.value.status == 404


def test_동시_등록은_한_계정만_성공한다(clients):
    _, runtime, ids = clients
    barrier = Barrier(2)

    def register(actor):
        try:
            with runtime.engine.begin() as connection:
                u = UnitOfWork(connection)
                barrier.wait(timeout=5)
                set_nickname(u, actor, {"nickname": "공유닉"}, {}, {}, runtime)
            return 200
        except AppError as error:
            return error.status

    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sorted(workers.map(register, [ids["author"], ids["reviewer"]])) == [
            200,
            409,
        ]


def test_회원_닉네임_http_권한_저장_조회(clients):
    from fastapi.testclient import TestClient

    from app.modules.auth.service import csrf, issue_session

    app, runtime, ids = clients
    client = TestClient(app)
    endpoint = "/api/v1/me/nickname"
    assert client.get(endpoint).status_code == 401
    with runtime.engine.begin() as connection:
        token = issue_session(UnitOfWork(connection), ids["reviewer"])
    client.cookies.set("haejwo_session", token)
    assert client.get(endpoint).json()["data"] == {"nickname": None}
    assert client.put(endpoint, json={"nickname": "검토담당"}).status_code == 403
    headers = {
        "Origin": runtime.config.origin,
        "X-CSRF-Token": csrf(runtime.config.session_secret, token),
    }
    saved = client.put(endpoint, headers=headers, json={"nickname": "검토담당"})
    assert saved.status_code == 200, saved.text
    assert client.get(endpoint).json()["data"] == {"nickname": "검토담당"}
    assert (
        client.get(
            "/api/v1/reviewers/lookup", params={"nickname": "검토담당"}
        ).status_code
        == 404
    )
    with runtime.engine.begin() as connection:
        author = issue_session(UnitOfWork(connection), ids["author"])
    client.cookies.set("haejwo_session", author)
    assert client.get(
        "/api/v1/reviewers/lookup", params={"nickname": "검토담당"}
    ).json()["data"] == {"nickname": "검토담당", "user_id": ids["reviewer"]}
