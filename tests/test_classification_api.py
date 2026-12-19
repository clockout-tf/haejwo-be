"""실제 인증·CSRF·멱등성 경계를 거치는 기밀 HTTP 계약."""

from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.modules.auth import companies
from app.modules.auth.service import csrf, issue_session
from app.modules.classification import initialize_policy
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from tests.api_contract_checks import assert_error, assert_success
from tests.test_report_edit_conflicts import _runtime, _seed_report


@pytest.fixture
def classification_http(postgres_database_url, tmp_path):
    runtime = _runtime(tmp_path, postgres_database_url)
    metadata.create_all(runtime.engine)
    seeded = _seed_report(runtime.engine, create_review=False, storage=runtime.storage)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        actor = seeded["owner_id"]
        token = issue_session(u, actor)
        document = u.add(
            "documents",
            owner_id=actor,
            source_id=None,
            external_id=None,
            title="가상 정책 자료",
            latest_version_id=None,
            tracked=False,
        )
        initialize_policy(u, "document", document["id"], "L1", actor)
        initialize_policy(u, "report", seeded["report_id"], "L1", actor)
        source = u.add(
            "sources",
            user_id=actor,
            kind="pc",
            purpose="input",
            locator="fixture-input-folder",
            status="active",
        )
    app = create_app(runtime.config)
    app.state.runtime = runtime
    with TestClient(app) as client:
        client.cookies.set("haejwo_session", token)

        def headers(key=None, *, idempotent=True):
            values = {
                "Origin": runtime.config.origin,
                "X-CSRF-Token": csrf(runtime.config.session_secret, token),
            }
            if idempotent:
                values["Idempotency-Key"] = key or str(uuid4())
            return values

        yield client, seeded, document["id"], source["id"], headers


@pytest.mark.parametrize("kind", ["document", "report"])
def test_등급_미리보기_요청_목록_자기승인거부와_멱등재조회(classification_http, kind):
    client, seeded, document_id, _, headers = classification_http
    if kind == "document":
        # 독립 승인 회귀만 현재 유효한 두 회사 관리자의 범위로 고정한다.
        with client.app.state.runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            company = companies.create(u, "가상 분류 회사", seeded["owner_id"], 1000000)
            u.add(
                "company_memberships",
                company_id=company["id"],
                user_id=seeded["reviewer_id"],
                active=True,
                is_admin=True,
                revision=1,
            )
            u.change(
                "documents",
                {"id": document_id},
                owner_id=None,
                owner_company_id=company["id"],
                owner_kind="company",
            )
    resource_id = document_id if kind == "document" else seeded["report_id"]
    resource_path = f"/{kind}s/{{{kind}_id}}/classification"
    url = f"/api/v1/{kind}s/{resource_id}/classification"
    body = {"target_classification": "L3", "expected_policy_version": 1}
    preview = client.post(
        url + "/preview", json=body, headers=headers(idempotent=False)
    )
    data = assert_success(resource_path + "/preview", "post", preview)
    assert data["effective_classification"] == "L3"
    key = str(uuid4())
    body["reason"] = "가상 자료 접근 제한"
    response = client.post(url + "/requests", json=body, headers=headers(key))
    request = assert_success(resource_path + "/requests", "post", response, 201)
    assert request["effective_classification"] == "L3"
    replay = client.post(url + "/requests", json=body, headers=headers(key))
    assert (
        assert_success(resource_path + "/requests", "post", replay, 201)["id"]
        == request["id"]
    )
    listing = assert_success(
        "/classification-requests", "get", client.get("/api/v1/classification-requests")
    )
    assert request["id"] in {item["id"] for item in listing["items"]}
    decision = client.post(
        f"/api/v1/classification-requests/{request['id']}/decision",
        json={
            "decision": "approve",
            "reason": "가상 확인",
            "expected_policy_version": request["policy_version"],
        },
        headers=headers(),
    )
    assert_error(decision, 403, "SELF_APPROVAL")


def test_출처_기본등급_변경은_중복키를_재조회하고_오래된버전을_거부한다(
    classification_http,
):
    client, seeded, _, source_id, headers = classification_http
    url = f"/api/v1/sources/{source_id}/classification-defaults/personal/{seeded['owner_id']}"
    route = "/sources/{source_id}/classification-defaults/{scope_type}/{scope_id}"
    body = {"classification_default": "L1", "expected_policy_version": 1}
    key = str(uuid4())
    response = client.put(url, json=body, headers=headers(key))
    result = assert_success(route, "put", response)
    assert result["policy_version"] == 2
    replay = client.put(url, json=body, headers=headers(key))
    assert assert_success(route, "put", replay) == result
    stale = client.put(url, json=body, headers=headers())
    assert_error(stale, 409, "CLASSIFICATION_CONFLICT")


def test_문서와_출처의_최초응답과_멱등재조회에_현재분류정보를_포함한다(
    classification_http,
):
    from app.core.command_replay import replay
    from app.modules.classification import set_source_default
    from app.modules.document.service import track
    from app.modules.settings.service import register_source

    client, seeded, document_id, _, _ = classification_http
    runtime = client.app.state.runtime
    actor = seeded["owner_id"]

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        document_result = track(
            u, actor, {"tracked": False}, {"document_id": document_id}, {}, runtime
        )
        document_replay = replay(
            u,
            actor,
            "setTracking",
            {"result_ref": document_id},
            {"tracked": False},
            {"document_id": document_id},
            {},
            runtime,
        )

        device = u.add("devices", user_id=actor, last_seen_at=u.timestamp)
        source_result = register_source(
            u,
            actor,
            {
                "kind": "pc",
                "purpose": "input",
                "device_id": device["id"],
                "locator": "fixture-source-folder",
            },
            {},
            {},
            runtime,
        )
        set_source_default(
            u,
            actor,
            source_result["id"],
            "personal",
            actor,
            {"classification_default": "L1", "expected_policy_version": 1},
        )
        source_replay = replay(
            u,
            actor,
            "registerSource",
            {"result_ref": source_result["id"]},
            {},
            {},
            {},
            runtime,
        )

    expected_classification = {
        "current_classification": "L1",
        "effective_classification": "L1",
        "confirmation_state": "confirmed",
        "owner_only_read": False,
        "sole_viewer_user_id": None,
        "policy_version": 1,
    }
    assert document_result["classification"] == expected_classification
    assert document_replay["classification"] == expected_classification
    assert source_result["classification_defaults"] == []
    assert source_replay["classification_defaults"] == [
        {
            "source_id": source_result["id"],
            "scope_type": "personal",
            "scope_id": actor,
            "classification_default": "L1",
            "policy_version": 2,
        }
    ]


def test_미인증_및_잘못된_등급입력은_정책을_바꾸지_않는다(classification_http):
    client, _, document_id, _, headers = classification_http
    url = f"/api/v1/documents/{document_id}/classification/requests"
    invalid = client.post(url, json={"target_classification": "L4"}, headers=headers())
    assert_error(invalid, 422, "VALIDATION_ERROR")
    client.cookies.clear()
    unauthenticated = client.post(url, json={}, headers=headers())
    assert_error(unauthenticated, 401, "AUTH_REQUIRED")


def test_회사_관리자가_독립_승인하고_하향은_결정_전까지_적용하지_않는다(
    classification_http,
):
    client, seeded, _, _, headers = classification_http
    from app.modules.auth import companies

    runtime = client.app.state.runtime
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        company = companies.create(u, "가상 정책 회사", seeded["owner_id"], 1000000)
        u.add(
            "company_memberships",
            company_id=company["id"],
            user_id=seeded["reviewer_id"],
            active=True,
            is_admin=True,
            revision=1,
        )
        document = u.add(
            "documents",
            owner_id=None,
            owner_company_id=company["id"],
            source_id=None,
            external_id=None,
            title="가상 회사 문서",
            latest_version_id=None,
            tracked=False,
        )
        initialize_policy(u, "document", document["id"], "L3", seeded["owner_id"])
        reviewer_token = issue_session(u, seeded["reviewer_id"])
    response = client.post(
        f"/api/v1/documents/{document['id']}/classification/requests",
        json={
            "target_classification": "L1",
            "expected_policy_version": 1,
            "reason": "가상 자료 검토",
        },
        headers=headers(),
    )
    request = assert_success(
        "/documents/{document_id}/classification/requests", "post", response, 201
    )
    assert request["effective_classification"] == "L3"
    client.cookies.set("haejwo_session", reviewer_token)
    url = "/api/v1/classification-requests?status=pending"
    restricted = client.get(url).json()["data"]["items"][0]
    assert "resource_title" not in restricted
    assert "request_reason" not in restricted
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.add(
            "resource_grants",
            resource_kind="document",
            resource_id=document["id"],
            user_id=seeded["reviewer_id"],
            role="reader",
            scope={},
            valid_until=u.timestamp + timedelta(days=1),
        )
    item = client.get(url).json()["data"]["items"][0]
    assert item["resource_title"] == "가상 회사 문서"
    assert item["requester_name"]
    assert item["request_reason"] == "가상 자료 검토"
    decision = client.post(
        f"/api/v1/classification-requests/{request['id']}/decision",
        json={
            "decision": "approve",
            "expected_policy_version": request["policy_version"],
            "reason": "독립 검토 완료",
        },
        headers={
            "Origin": runtime.config.origin,
            "X-CSRF-Token": csrf(runtime.config.session_secret, reviewer_token),
            "Idempotency-Key": str(uuid4()),
        },
    )
    result = assert_success(
        "/classification-requests/{request_id}/decision", "post", decision
    )
    assert result["status"] == "approved"
    assert result["effective_classification"] == "L1"
