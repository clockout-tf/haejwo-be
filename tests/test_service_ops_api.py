"""서비스 관리자 API의 PostgreSQL 권한·팀·집계 회귀."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Event
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app import main as app_main
from app.bootstrap import Runtime
from app.core.config import Config
from app.core.contracts import SCHEMAS, validate
from app.core.surface import ApiSurface
from app.main import create_app
from app.modules.auth.service import csrf, issue_session
from app.modules.service_ops import service as service_ops
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from scripts.manage_service_operator import change_grant
from tests.api_contract_checks import assert_error, assert_success


@pytest.fixture
def ops_case(postgres_database_url, tmp_path, validate_pdf_test_fonts):
    regular, bold = validate_pdf_test_fonts
    config = Config(
        _env_file=None,
        app_env="test",
        api_surface=ApiSurface.OPERATOR,
        use_test_adapters=True,
        cookie_secure=False,
        database_url=postgres_database_url,
        document_index_backend="memory",
        storage_dir=tmp_path / "storage",
        session_secret="service-ops-test-secret",
        origin="http://testserver",
        pdf_font_regular=regular,
        pdf_font_bold=bold,
        test_login_key="service-ops-test-key",
        test_run_id="haejwo-e2e-123456789abc",
    )
    runtime = Runtime(config)
    metadata.create_all(runtime.engine)
    ids = {key: str(uuid4()) for key in ("operator", "outsider", "one", "two", "three")}
    sessions = {}
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        for key, user_id in ids.items():
            u.add(
                "users",
                id=user_id,
                google_sub=f"service-ops-{key}",
                email=f"{key}@example.test",
                display_name=f"{key} fixture",
                status="active",
                state_version=1,
            )
        u.add(
            "service_operator_grants",
            user_id=ids["operator"],
            granted_at=u.timestamp,
            revoked_at=None,
        )
        for key in ("operator", "outsider"):
            sessions[key] = issue_session(u, ids[key], surface=config.api_surface)

    app = create_app(config)
    app.state.runtime = runtime
    with TestClient(app) as client:
        yield client, runtime, config, ids, sessions


def _headers(config, session, *, mutation=False):
    headers = {"origin": config.origin}
    if mutation:
        headers["x-csrf-token"] = csrf(config.session_secret, session)
    return headers


def _login(client, config, session):
    client.cookies.set(config.session_cookie_name, session)
    return _headers(config, session)


def _usage_attempt(
    u,
    *,
    owner_id,
    user_id,
    started_at,
    usage_state,
    access_state="active",
    expires_at=None,
    input_tokens=None,
    output_tokens=None,
    reserved_cost=None,
    actual_cost=None,
):
    expiry = expires_at or (u.timestamp + timedelta(days=10))
    job = u.add(
        "jobs",
        owner_id=owner_id,
        kind="generate_report",
        target_id=str(uuid4()),
        effect_key=f"ops-test:{uuid4()}",
        status="succeeded",
        attempt_count=1,
        recovery_round=0,
        lease_epoch=1,
        input_ref={},
        reconcile_count=0,
        created_at=started_at,
        expires_at=expiry,
        access_state=access_state,
    )
    u.add(
        "job_attempts",
        job_id=job["id"],
        recovery_round=0,
        attempt_no=1,
        lease_epoch=1,
        started_at=started_at,
        created_at=started_at,
        expires_at=expiry,
        access_state=access_state,
        usage_state=usage_state,
        usage_user_id=user_id,
        actual_input_tokens=input_tokens,
        actual_output_tokens=output_tokens,
        actual_cost_microusd=actual_cost,
        input_token_estimate=1
        if usage_state in {"reserved", "unknown", "confirmed"}
        else None,
        output_token_limit=1
        if usage_state in {"reserved", "unknown", "confirmed"}
        else None,
        reserved_cost_microusd=reserved_cost or 0
        if usage_state in {"reserved", "unknown", "confirmed"}
        else None,
        pricing_snapshot={}
        if usage_state in {"reserved", "unknown", "confirmed"}
        else None,
    )


def _add_document(u, owner_id, title):
    document = u.add(
        "documents",
        owner_id=owner_id,
        source_id=None,
        external_id=None,
        title=title,
        latest_version_id=None,
        tracked=False,
    )
    version = u.add(
        "document_versions",
        owner_id=owner_id,
        document_id=document["id"],
        version_no=1,
        parent_version_id=None,
        source_version_ref=None,
        file_ref_id=None,
        extraction_version="test-v1",
        extracted_text="팀과 독립된 개인 문서",
        extraction_metadata={},
        source_modified_at=None,
    )
    u.change("documents", {"id": document["id"]}, latest_version_id=version["id"])
    return document


def _add_file_ref(
    u, owner_id, size, *, blob_id=None, expires_at=None, access_state="active"
):
    if blob_id is None:
        digest = uuid4().hex * 2
        blob = u.add(
            "file_blobs",
            sha256=digest,
            size_bytes=size,
            object_key=f"haejwo/ops-test-{uuid4().hex}",
            state="available",
        )
        blob_id = blob["id"]
    return u.add(
        "file_refs",
        blob_id=blob_id,
        owner_id=owner_id,
        kind="service_ops_test",
        resource_id=str(uuid4()),
        filename="fixture.txt",
        media_type="text/plain",
        access_state=access_state,
        expires_at=expires_at or (u.timestamp + timedelta(days=1)),
    )


def _add_reservation(u, owner_id, size, *, expires_at=None):
    return u.add(
        "upload_reservations",
        owner_id=owner_id,
        upload_key=str(uuid4()),
        declared_bytes=size,
        status="reserved",
        purpose="backup",
        filename="pending.txt",
        media_type="text/plain",
        expires_at=expires_at or (u.timestamp + timedelta(minutes=30)),
    )


def test_서비스_관리자만_팀을_조회하고_일반_사용자의_거부를_감사한다(ops_case):
    client, runtime, config, ids, sessions = ops_case
    _login(client, config, sessions["outsider"])

    denied = client.get("/api/v1/ops/teams")

    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "ACCESS_DENIED"
    assert denied.json()["error"]["request_id"] == denied.headers["X-Request-ID"]
    assert denied.headers["Cache-Control"] == "no-store"
    validate(SCHEMAS["ErrorResponse"], denied.json())
    with runtime.engine.begin() as connection:
        events = UnitOfWork(connection).rows(
            "service_operator_audit_events",
            action="teams_read",
            actor_id=ids["outsider"],
        )
    assert len(events) == 1
    assert events[0]["outcome"] == "denied"


def test_이메일_조회는_활성_계정만_사용하고_중복_계정의_식별정보를_숨긴다(ops_case):
    client, runtime, config, ids, sessions = ops_case
    _login(client, config, sessions["operator"])
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change("users", {"id": ids["one"]}, email="shared@example.test")
        u.add(
            "users",
            id=str(uuid4()),
            google_sub="service-ops-inactive-duplicate",
            email="shared@example.test",
            display_name="inactive fixture",
            status="withdrawn",
            state_version=1,
        )

    with runtime.engine.begin() as connection:
        before_version = UnitOfWork(connection).get("users", ids["operator"])[
            "state_version"
        ]

    found = client.post(
        "/api/v1/ops/users/lookup",
        json={"email": "SHARED@example.test"},
        headers=_headers(config, sessions["operator"], mutation=True),
    )
    assert found.status_code == 200
    assert found.json()["data"]["user_id"] == ids["one"]
    with runtime.engine.begin() as connection:
        after_version = UnitOfWork(connection).get("users", ids["operator"])[
            "state_version"
        ]
    assert after_version == before_version

    missing_team = client.post(
        "/api/v1/ops/users/lookup",
        json={"email": "member@example.test", "org_id": str(uuid4())},
        headers=_headers(config, sessions["operator"], mutation=True),
    )
    assert_error(missing_team, 404, "RESOURCE_NOT_FOUND")

    duplicate_id = str(uuid4())
    with runtime.engine.begin() as connection:
        UnitOfWork(connection).add(
            "users",
            id=duplicate_id,
            google_sub="service-ops-active-duplicate",
            email="shared@example.test",
            display_name="active fixture",
            status="active",
            state_version=1,
        )
    duplicate = client.post(
        "/api/v1/ops/users/lookup",
        json={"email": "shared@example.test"},
        headers=_headers(config, sessions["operator"], mutation=True),
    )

    body = duplicate.json()
    assert duplicate.status_code == 422
    assert body["error"]["code"] == "VALIDATION_ERROR"
    assert "shared@example.test" not in str(body)
    assert ids["one"] not in str(body)
    assert duplicate_id not in str(body)


def test_팀_변경은_revision을_확인하고_동시_요청_중_하나만_반영한다(ops_case):
    client, runtime, config, ids, sessions = ops_case
    _login(client, config, sessions["operator"])
    assert_error(
        client.get(f"/api/v1/ops/teams/{uuid4()}/members"),
        404,
        "RESOURCE_NOT_FOUND",
    )
    idempotency_key = str(uuid4())
    create_headers = {
        **_headers(config, sessions["operator"], mutation=True),
        "idempotency-key": idempotency_key,
    }
    created = client.post(
        "/api/v1/ops/teams",
        json={"name": "검증 팀", "initial_admin_user_id": ids["one"]},
        headers=create_headers,
    )
    assert created.status_code == 201, created.text
    team = created.json()["data"]
    replayed = client.post(
        "/api/v1/ops/teams",
        json={"name": "검증 팀", "initial_admin_user_id": ids["one"]},
        headers=create_headers,
    )
    assert replayed.status_code == 201
    assert replayed.json()["data"]["id"] == team["id"]

    members = client.get(f"/api/v1/ops/teams/{team['id']}/members")
    page = assert_success("/ops/teams/{org_id}/members", "get", members)
    assert {member["user_id"] for member in page["items"]} == {ids["one"]}

    def add_member(user_id):
        return client.put(
            f"/api/v1/ops/teams/{team['id']}/members/{user_id}",
            json={
                "expected_revision": team["revision"],
                "expected_state": "absent",
                "state": "member",
            },
            headers={
                **_headers(config, sessions["operator"], mutation=True),
                "idempotency-key": str(uuid4()),
            },
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(add_member, (ids["two"], ids["three"])))
    assert sorted(response.status_code for response in responses) == [200, 409]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        current_team = u.get("organizations", team["id"])
        assert current_team["revision"] == team["revision"] + 1
        memberships = u.rows("org_memberships", org_id=team["id"], active=True)
    assert len(memberships) == 2


def test_팀_저장량은_단일팀과_다중팀을_나누고_물리량은_미확인으로_표시한다(ops_case):
    client, runtime, config, ids, sessions = ops_case
    _login(client, config, sessions["operator"])
    team_ids = []
    for name, admin_id in (("첫 팀", ids["one"]), ("둘째 팀", ids["two"])):
        response = client.post(
            "/api/v1/ops/teams",
            json={"name": name, "initial_admin_user_id": admin_id},
            headers={
                **_headers(config, sessions["operator"], mutation=True),
                "idempotency-key": str(uuid4()),
            },
        )
        assert response.status_code == 201, response.text
        team_ids.append(response.json()["data"]["id"])
    for org_id, user_id in ((team_ids[0], ids["two"]),):
        added = client.put(
            f"/api/v1/ops/teams/{org_id}/members/{user_id}",
            json={
                "expected_revision": 1,
                "expected_state": "absent",
                "state": "member",
            },
            headers={
                **_headers(config, sessions["operator"], mutation=True),
                "idempotency-key": str(uuid4()),
            },
        )
        assert added.status_code == 200
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        shared_blob = u.add(
            "file_blobs",
            sha256=uuid4().hex * 2,
            size_bytes=11,
            object_key=f"haejwo/ops-test-{uuid4().hex}",
            state="available",
        )
        _add_file_ref(u, ids["one"], 11, blob_id=shared_blob["id"])
        _add_file_ref(u, ids["one"], 11, blob_id=shared_blob["id"])
        _add_file_ref(u, ids["one"], 100, expires_at=u.timestamp - timedelta(seconds=1))
        _add_file_ref(u, ids["one"], 200, access_state="inaccessible")
        _add_file_ref(u, ids["two"], 29)
        _add_reservation(u, ids["one"], 2)
        _add_reservation(
            u, ids["one"], 500, expires_at=u.timestamp - timedelta(seconds=1)
        )
        _add_reservation(u, ids["two"], 3)

    response = client.get(f"/api/v1/ops/usage?scope=team&org_id={team_ids[0]}")

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["single_team"] == {"used_bytes": 22, "reserved_bytes": 2}
    assert data["multi_team"] == {"used_bytes": 29, "reserved_bytes": 3}
    assert data["org_id"] == team_ids[0]

    service = client.get("/api/v1/ops/usage?scope=service")
    assert service.status_code == 200
    assert service.json()["data"]["storage"] == {
        "used_bytes": 51,
        "reserved_bytes": 5,
    }
    assert service.json()["data"]["physical"] == {
        "status": "unavailable",
        "bytes": None,
        "as_of": None,
    }


def test_서비스_물리저장량은_S3에서_조회한_bytes와_기준시각을_반환한다(
    ops_case, monkeypatch
):
    client, runtime, config, ids, sessions = ops_case
    _login(client, config, sessions["operator"])
    monkeypatch.setattr(runtime.physical_storage, "physical_usage", lambda: 123)

    response = client.get("/api/v1/ops/usage?scope=service")

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["physical"] == {
        "status": "available",
        "bytes": 123,
        "as_of": data["physical"]["as_of"],
    }
    measured_at = datetime.fromisoformat(data["physical"]["as_of"])
    database_at = datetime.fromisoformat(data["as_of"])
    assert measured_at < database_at


def test_물리_저장량_조회_중_운영_권한을_회수하면_결과를_반환하지_않는다(
    ops_case, monkeypatch
):
    client, runtime, config, ids, sessions = ops_case
    _login(client, config, sessions["operator"])

    def revoke_during_measurement():
        assert runtime.engine.pool.checkedout() == 0
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            u.change(
                "service_operator_grants",
                {"user_id": ids["operator"]},
                revoked_at=u.timestamp,
            )
        return 123

    monkeypatch.setattr(
        runtime.physical_storage, "physical_usage", revoke_during_measurement
    )
    response = client.get("/api/v1/ops/usage?scope=service")

    assert_error(response, 403, "ACCESS_DENIED")
    assert "physical" not in response.json()


def test_일반_사용자의_물리_저장량_조회는_S3를_호출하지_않고_행위자를_감사한다(
    ops_case, monkeypatch
):
    client, runtime, config, ids, sessions = ops_case
    _login(client, config, sessions["outsider"])
    calls = []
    monkeypatch.setattr(
        runtime.physical_storage, "physical_usage", lambda: calls.append(1)
    )

    response = client.get("/api/v1/ops/usage?scope=service")

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "ACCESS_DENIED"
    assert calls == []
    with runtime.engine.begin() as connection:
        events = UnitOfWork(connection).rows(
            "service_operator_audit_events", action="usage_read"
        )
    assert len(events) == 1
    assert events[0]["actor_id"] == ids["outsider"]
    assert events[0]["actor_kind"] == "user"
    assert events[0]["outcome"] == "denied"
    assert events[0]["request_id"] == response.headers["X-Request-ID"]


def test_개인_AI_사용량은_유효한기간과_시도만집계하고_미귀속시_부분집계로표시한다(
    ops_case,
):
    client, runtime, config, ids, sessions = ops_case
    _login(client, config, sessions["operator"])
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        end = u.timestamp - timedelta(minutes=1)
        start = end - timedelta(days=1)
        inside = start + timedelta(hours=1)
        _usage_attempt(
            u,
            owner_id=ids["one"],
            user_id=ids["one"],
            started_at=inside,
            usage_state="confirmed",
            input_tokens=12,
            output_tokens=7,
            actual_cost=230,
        )
        _usage_attempt(
            u,
            owner_id=ids["one"],
            user_id=ids["one"],
            started_at=inside,
            usage_state="reserved",
            reserved_cost=400,
        )
        _usage_attempt(
            u,
            owner_id=ids["one"],
            user_id=ids["one"],
            started_at=inside,
            usage_state="unknown",
            reserved_cost=500,
        )
        _usage_attempt(
            u,
            owner_id=ids["two"],
            user_id=None,
            started_at=inside,
            usage_state="confirmed",
            input_tokens=99,
            output_tokens=99,
            actual_cost=990,
        )
        _usage_attempt(
            u,
            owner_id=ids["one"],
            user_id=ids["one"],
            started_at=inside,
            usage_state="confirmed",
            access_state="blocked",
            input_tokens=80,
            output_tokens=80,
            actual_cost=800,
        )
        _usage_attempt(
            u,
            owner_id=ids["one"],
            user_id=ids["one"],
            started_at=inside,
            usage_state="confirmed",
            expires_at=end - timedelta(seconds=1),
            input_tokens=70,
            output_tokens=70,
            actual_cost=700,
        )
        _usage_attempt(
            u,
            owner_id=ids["one"],
            user_id=ids["one"],
            started_at=start - timedelta(seconds=1),
            usage_state="confirmed",
            input_tokens=60,
            output_tokens=60,
            actual_cost=600,
        )

    response = client.get(
        f"/api/v1/ops/users/{ids['one']}/ai-usage",
        params={"period_start": start.isoformat(), "period_end": end.isoformat()},
    )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["coverage"] == "partial"
    assert data["ai"] == {
        "confirmed_input_tokens": 12,
        "confirmed_output_tokens": 7,
        "confirmed_cost_microusd": 230,
        "reserved_cost_microusd": 900,
        "unknown_attempt_count": 1,
    }
    missing_user = client.get(
        f"/api/v1/ops/users/{uuid4()}/ai-usage",
        params={"period_start": start.isoformat(), "period_end": end.isoformat()},
    )
    assert_error(missing_user, 404, "RESOURCE_NOT_FOUND")
    invalid_period = client.get(
        f"/api/v1/ops/users/{ids['one']}/ai-usage",
        params={"period_start": end.isoformat(), "period_end": start.isoformat()},
    )
    assert_error(invalid_period, 422, "VALIDATION_ERROR")


def test_개인_AI_사용량은_시작시각을_포함하고_종료시각과_다른_사용자를_제외한다(
    ops_case,
):
    client, runtime, config, ids, sessions = ops_case
    _login(client, config, sessions["operator"])
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        end = u.timestamp - timedelta(minutes=1)
        start = end - timedelta(hours=1)
        for owner, started_at, amount in (
            ("one", start, 10),
            ("one", end, 100),
            ("two", start, 1000),
        ):
            _usage_attempt(
                u,
                owner_id=ids[owner],
                user_id=ids[owner],
                started_at=started_at,
                usage_state="confirmed",
                input_tokens=amount,
                output_tokens=amount,
                actual_cost=amount,
            )

    response = client.get(
        f"/api/v1/ops/users/{ids['one']}/ai-usage",
        params={"period_start": start.isoformat(), "period_end": end.isoformat()},
    )

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["coverage"] == "complete"
    assert data["ai"] == {
        "confirmed_input_tokens": 10,
        "confirmed_output_tokens": 10,
        "confirmed_cost_microusd": 10,
        "reserved_cost_microusd": 0,
        "unknown_attempt_count": 0,
    }


def test_운영_권한_배포절차의_부여와회수후에는_기존권한요청도차단한다(
    ops_case, monkeypatch
):
    client, runtime, config, ids, sessions = ops_case
    monkeypatch.setenv("DATABASE_URL", str(runtime.config.database_url))
    _login(client, config, sessions["outsider"])

    before = client.get("/api/v1/ops/teams")
    assert before.status_code == 403
    change_grant("grant", ids["outsider"])
    granted = client.get("/api/v1/ops/teams")
    assert granted.status_code == 200

    create_key = str(uuid4())
    created = client.post(
        "/api/v1/ops/teams",
        json={"name": "권한 회수 후 재실행", "initial_admin_user_id": ids["one"]},
        headers={
            **_headers(config, sessions["outsider"], mutation=True),
            "idempotency-key": create_key,
        },
    )
    assert created.status_code == 201, created.text
    replay_headers = {
        **_headers(config, sessions["outsider"], mutation=True),
        "idempotency-key": create_key,
    }

    change_grant("revoke", ids["outsider"])
    denied_read = client.get("/api/v1/ops/teams")
    denied_replay = client.post(
        "/api/v1/ops/teams",
        json={"name": "권한 회수 후 재실행", "initial_admin_user_id": ids["one"]},
        headers=replay_headers,
    )

    assert denied_read.status_code == 403
    assert denied_replay.status_code == 403
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        grant = u.one("service_operator_grants", user_id=ids["outsider"], live=False)
        grant_events = u.rows(
            "service_operator_audit_events", target_id=ids["outsider"], live=False
        )
        assert grant["revoked_at"] is not None
    assert {event["action"] for event in grant_events} == {"grant", "revoke"}


def test_팀이_없으면_목록과_전체_건수가_비어있다(ops_case):
    client, _, config, _, sessions = ops_case
    _login(client, config, sessions["operator"])

    response = client.get("/api/v1/ops/teams")

    assert response.status_code == 200
    assert response.json()["data"] == {
        "items": [],
        "next_cursor": None,
        "total_count": 0,
    }


def test_팀_목록의_전체_건수는_페이지_크기와_커서에_영향받지_않는다(ops_case):
    client, runtime, config, ids, sessions = ops_case
    _login(client, config, sessions["operator"])
    with runtime.engine.begin() as connection:
        unit = UnitOfWork(connection)
        teams = [
            unit.add("organizations", name=f"목록 팀 {index}", revision=1)["id"]
            for index in range(4)
        ]
        teams.sort()
        unit.add(
            "org_memberships",
            org_id=teams[1],
            user_id=ids["one"],
            active=True,
            is_admin=True,
        )

    first = client.get("/api/v1/ops/teams", params={"limit": 2}).json()["data"]
    assert [team["id"] for team in first["items"]] == teams[:2]
    assert first["items"][1]["active_admin_count"] == 1
    assert first["next_cursor"] == teams[1]
    second = client.get(
        "/api/v1/ops/teams", params={"limit": 3, "cursor": first["next_cursor"]}
    ).json()["data"]
    assert [team["id"] for team in second["items"]] == teams[2:]
    assert second["next_cursor"] is None
    assert first["total_count"] == second["total_count"] == len(teams)

    for cursor in ("invalid-cursor", str(uuid4()), teams[0].upper()):
        response = client.get("/api/v1/ops/teams", params={"cursor": cursor})
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "VALIDATION_ERROR"


def test_팀을_제거해도_집계하고_영구_삭제_후에는_제외한다(ops_case):
    from app.modules.lifecycle.team_purge import process_due

    client, runtime, config, ids, sessions = ops_case
    _login(client, config, sessions["operator"])
    headers = _headers(config, sessions["operator"], mutation=True)
    forbidden = client.post(
        "/api/v1/ops/teams",
        json={"name": "운영자 소속 불가", "initial_admin_user_id": ids["operator"]},
        headers={**headers, "idempotency-key": str(uuid4())},
    )
    assert forbidden.status_code == 409
    assert forbidden.json()["error"]["code"] == "INVALID_STATE"
    created = client.post(
        "/api/v1/ops/teams",
        json={"name": "삭제 대기 팀", "initial_admin_user_id": ids["one"]},
        headers={**headers, "idempotency-key": str(uuid4())},
    )
    assert created.status_code == 201
    team = created.json()["data"]
    assert client.get("/api/v1/ops/teams").json()["data"]["total_count"] == 1

    stale = client.post(
        f"/api/v1/ops/teams/{team['id']}/retire",
        json={"expected_revision": team["revision"] + 1},
        headers={**headers, "idempotency-key": str(uuid4())},
    )
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "INVALID_STATE"

    retired = client.post(
        f"/api/v1/ops/teams/{team['id']}/retire",
        json={"expected_revision": team["revision"]},
        headers={**headers, "idempotency-key": str(uuid4())},
    )
    assert retired.status_code == 200
    waiting = client.get("/api/v1/ops/teams").json()["data"]
    assert waiting["total_count"] == 1
    assert waiting["items"][0]["status"] == "retired"

    with runtime.engine.begin() as connection:
        unit = UnitOfWork(connection)
        due = unit.timestamp - timedelta(seconds=1)
        unit.change("organizations", {"id": team["id"]}, purge_due_at=due)
        unit.change("team_purge_tasks", {"org_id": team["id"]}, purge_due_at=due)
    process_due(runtime)

    cleared = client.get("/api/v1/ops/teams").json()["data"]
    assert cleared["total_count"] == 0
    assert cleared["items"] == []
    assert (
        client.get("/api/v1/ops/teams", params={"cursor": team["id"]}).status_code
        == 422
    )


def test_팀_제거는_추가접근을막고_개인문서와_다른팀을보존한다(ops_case):
    client, runtime, config, ids, sessions = ops_case
    _login(client, config, sessions["operator"])
    created = []
    for name, admin_id in (("제거 대상", ids["one"]), ("보존 대상", ids["two"])):
        response = client.post(
            "/api/v1/ops/teams",
            json={"name": name, "initial_admin_user_id": admin_id},
            headers={
                **_headers(config, sessions["operator"], mutation=True),
                "idempotency-key": str(uuid4()),
            },
        )
        assert response.status_code == 201, response.text
        created.append(response.json()["data"])
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        document = _add_document(u, ids["one"], "팀과 독립된 문서")
        u.add("storage_usage", owner_id=ids["one"], used_bytes=41, reserved_bytes=2)

    retired = client.post(
        f"/api/v1/ops/teams/{created[0]['id']}/retire",
        json={"expected_revision": created[0]["revision"]},
        headers={
            **_headers(config, sessions["operator"], mutation=True),
            "idempotency-key": str(uuid4()),
        },
    )
    assert retired.status_code == 200, retired.text
    blocked = client.put(
        f"/api/v1/ops/teams/{created[0]['id']}/members/{ids['three']}",
        json={
            "expected_revision": retired.json()["data"]["revision"],
            "expected_state": "absent",
            "state": "member",
        },
        headers={
            **_headers(config, sessions["operator"], mutation=True),
            "idempotency-key": str(uuid4()),
        },
    )

    assert blocked.status_code == 404
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("users", ids["one"])["status"] == "active"
        assert u.get("documents", document["id"])["title"] == "팀과 독립된 문서"
        assert u.one("document_versions", document_id=document["id"]) is not None
        assert u.get("organizations", created[1]["id"])["retired_at"] is None
        assert u.one("org_memberships", org_id=created[1]["id"], active=True)
        assert u.one("storage_usage", owner_id=ids["one"])["used_bytes"] == 41


def test_감사기록을저장하지못하면_팀생성도롤백한다(ops_case, monkeypatch):

    client, runtime, config, ids, sessions = ops_case
    _login(client, config, sessions["operator"])

    def fail_audit(*args, **kwargs):
        raise RuntimeError("audit unavailable")

    monkeypatch.setattr(service_ops, "audit", fail_audit)
    response = client.post(
        "/api/v1/ops/teams",
        json={"name": "감사 실패", "initial_admin_user_id": ids["one"]},
        headers={
            **_headers(config, sessions["operator"], mutation=True),
            "idempotency-key": str(uuid4()),
        },
    )

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "INTERNAL_ERROR"
    assert response.json()["error"]["request_id"] == response.headers["X-Request-ID"]
    assert response.headers["Cache-Control"] == "no-store"
    validate(SCHEMAS["ErrorResponse"], response.json())
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert not [
            row
            for row in u.rows("organizations", live=False)
            if row["name"] == "감사 실패"
        ]
        assert u.one("org_memberships", user_id=ids["one"], live=False) is None


def test_감사기록실패시_민감조회응답을반환하지않는다(ops_case, monkeypatch):
    client, runtime, config, ids, sessions = ops_case
    _login(client, config, sessions["operator"])
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change("users", {"id": ids["one"]}, email="private-audit@example.test")
        u.add(
            "storage_usage",
            owner_id=ids["one"],
            used_bytes=7654321,
            reserved_bytes=123,
        )
        end = u.timestamp - timedelta(seconds=1)
        start = end - timedelta(hours=1)
        _usage_attempt(
            u,
            owner_id=ids["one"],
            user_id=ids["one"],
            started_at=start + timedelta(minutes=1),
            usage_state="confirmed",
            input_tokens=765432,
            output_tokens=123456,
            actual_cost=987654,
        )

    def fail_audit(*args, **kwargs):
        raise RuntimeError("audit unavailable")

    monkeypatch.setattr(service_ops, "audit", fail_audit)
    responses = [
        client.get(
            f"/api/v1/ops/users/{ids['one']}/ai-usage",
            params={"period_start": start.isoformat(), "period_end": end.isoformat()},
        ),
        client.get(
            "/api/v1/ops/usage",
            params={"scope": "user", "user_id": ids["one"]},
        ),
        client.post(
            "/api/v1/ops/users/lookup",
            json={"email": "private-audit@example.test"},
            headers=_headers(config, sessions["operator"], mutation=True),
        ),
    ]

    assert [response.status_code for response in responses] == [500, 500, 500]
    assert all(
        response.json()["error"]["code"] == "INTERNAL_ERROR" for response in responses
    )
    assert all(
        marker not in response.text
        for response in responses
        for marker in (
            ids["one"],
            "private-audit@example.test",
            "7654321",
            "765432",
            "987654",
        )
    )


def test_서비스관리자는_자기팀소속을변경할수없다(ops_case):
    client, runtime, config, ids, sessions = ops_case
    _login(client, config, sessions["operator"])
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        team = u.add(
            "organizations",
            name="운영자 소속",
            retired_at=None,
            purge_due_at=None,
            revision=1,
        )
        u.add(
            "org_memberships",
            org_id=team["id"],
            user_id=ids["operator"],
            active=True,
            is_admin=True,
        )

    response = client.put(
        f"/api/v1/ops/teams/{team['id']}/members/{ids['operator']}",
        json={
            "expected_revision": 1,
            "expected_state": "admin",
            "state": "inactive",
        },
        headers={
            **_headers(config, sessions["operator"], mutation=True),
            "idempotency-key": str(uuid4()),
        },
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "INVALID_STATE"
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        membership = u.one(
            "org_memberships", org_id=team["id"], user_id=ids["operator"]
        )
        assert membership["active"] is True
        assert membership["is_admin"] is True
        assert u.get("organizations", team["id"])["revision"] == 1


@pytest.mark.parametrize("desired", ["member", "inactive"])
def test_마지막활성팀관리자는_제거하거나강등할수없다(ops_case, desired):
    client, runtime, config, ids, sessions = ops_case
    _login(client, config, sessions["operator"])
    created = client.post(
        "/api/v1/ops/teams",
        json={"name": "마지막 관리자", "initial_admin_user_id": ids["one"]},
        headers={
            **_headers(config, sessions["operator"], mutation=True),
            "idempotency-key": str(uuid4()),
        },
    )
    assert created.status_code == 201, created.text
    team = created.json()["data"]

    response = client.put(
        f"/api/v1/ops/teams/{team['id']}/members/{ids['one']}",
        json={
            "expected_revision": team["revision"],
            "expected_state": "admin",
            "state": desired,
        },
        headers={
            **_headers(config, sessions["operator"], mutation=True),
            "idempotency-key": str(uuid4()),
        },
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "INVALID_STATE"
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        membership = u.one("org_memberships", org_id=team["id"], user_id=ids["one"])
        assert membership["active"] is True
        assert membership["is_admin"] is True
        assert u.get("organizations", team["id"])["revision"] == team["revision"]


def test_팀관리자만으로는_서비스운영API를호출할수없다(ops_case):
    client, runtime, config, ids, sessions = ops_case
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        team = u.add(
            "organizations",
            name="팀 관리자 권한만",
            retired_at=None,
            purge_due_at=None,
            revision=1,
        )
        u.add(
            "org_memberships",
            org_id=team["id"],
            user_id=ids["outsider"],
            active=True,
            is_admin=True,
        )
    _login(client, config, sessions["outsider"])

    assert_error(client.get("/api/v1/me"), 403, "ACCESS_DENIED")
    assert_error(client.get("/api/v1/ops/teams"), 403, "ACCESS_DENIED")
    assert_error(
        client.get(f"/api/v1/ops/teams/{team['id']}/members"),
        403,
        "ACCESS_DENIED",
    )
    assert_error(
        client.get(
            f"/api/v1/ops/users/{ids['one']}/ai-usage",
            params={
                "period_start": "2026-11-01T00:00:00Z",
                "period_end": "2026-11-02T00:00:00Z",
            },
        ),
        403,
        "ACCESS_DENIED",
    )
    assert_error(
        client.post(
            "/api/v1/ops/users/lookup",
            json={"email": "member@example.test"},
            headers=_headers(config, sessions["outsider"], mutation=True),
        ),
        403,
        "ACCESS_DENIED",
    )
    with runtime.engine.begin() as connection:
        assert (
            UnitOfWork(connection).get("organizations", team["id"])["retired_at"]
            is None
        )


def test_권한회수와_운영변경이경합하면_회수후변경을확정하지않는다(
    ops_case, monkeypatch
):
    client, runtime, config, ids, sessions = ops_case
    monkeypatch.setenv("DATABASE_URL", str(runtime.config.database_url))
    _login(client, config, sessions["operator"])
    authenticated = Event()
    continue_request = Event()
    original_authenticate = app_main.authenticate_request
    auth_calls = 0

    def pause_after_initial_auth(u, cookie, expected_user):
        nonlocal auth_calls
        user = original_authenticate(u, cookie, expected_user)
        auth_calls += 1
        if auth_calls == 1:
            authenticated.set()
            assert continue_request.wait(timeout=10)
        return user

    monkeypatch.setattr(app_main, "authenticate_request", pause_after_initial_auth)
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(
            client.post,
            "/api/v1/ops/teams",
            json={"name": "회수 경합 대상", "initial_admin_user_id": ids["one"]},
            headers={
                **_headers(config, sessions["operator"], mutation=True),
                "idempotency-key": str(uuid4()),
            },
        )
        assert authenticated.wait(timeout=10)
        change_grant("revoke", ids["operator"])
        continue_request.set()
        response = future.result(timeout=10)

    assert response.status_code == 403
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert not [
            team
            for team in u.rows("organizations", live=False)
            if team["name"] == "회수 경합 대상"
        ]
        grant = u.one("service_operator_grants", user_id=ids["operator"], live=False)
        assert grant["revoked_at"] is not None


def test_운영_집계응답은_다른사용자의_개인문서와_보고서본문을_포함하지않는다(
    ops_case,
):
    client, runtime, config, ids, sessions = ops_case
    _login(client, config, sessions["operator"])
    private_marker = "synthetic-private-business-content-111"

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        document = _add_document(u, ids["one"], f"{private_marker}-document-title")
        document_version = u.one("document_versions", document_id=document["id"])
        u.change(
            "document_versions",
            {"id": document_version["id"]},
            extracted_text=f"{private_marker}-document-body",
        )
        workflow = u.add("workflows", owner_id=ids["one"], start_key=str(uuid4()))
        report = u.add(
            "reports",
            workflow_id=workflow["id"],
            owner_id=ids["one"],
            known_max_version=1,
            state_version=1,
        )
        revision = u.add(
            "report_revisions",
            owner_id=ids["one"],
            workflow_id=workflow["id"],
            report_id=report["id"],
            version_no=1,
            title=f"{private_marker}-report-title",
            body={"sections": [{"text": f"{private_marker}-report-body"}]},
            source_refs=[],
            delivery_config={},
        )
        u.change(
            "reports",
            {"id": report["id"]},
            latest_revision_id=revision["id"],
        )

    response = client.get("/api/v1/ops/usage", params={"scope": "service"})

    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert set(data) == {"scope", "as_of", "storage", "physical"}
    assert set(data["storage"]) == {"used_bytes", "reserved_bytes"}
    assert set(data["physical"]) == {"status", "bytes", "as_of"}
    assert private_marker not in response.text
