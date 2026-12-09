"""실제 보고서 조회의 응답 계약과 사용자별 접근 제한을 검증한다."""

from uuid import uuid4

from fastapi.testclient import TestClient

from app.main import create_app
from app.modules.auth.service import csrf, issue_session
from app.platform.database.store import UnitOfWork
from tests.api_contract_checks import assert_error, assert_success

pytest_plugins = ("tests.test_report_edit_conflicts",)


def test_업무와_보고서_상세의_계약과_타인_접근_제한을_검증한다(review_http_case):
    runtime, seeded, outputs, _, _ = review_http_case
    outsider_id = str(uuid4())
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        # 기존 편집 테스트 자료의 내부용 실행 종류를 공개 API 계약에 맞춘다.
        unit_of_work.change("workflow_runs", {"id": seeded["run_id"]}, kind="initial")
        unit_of_work.add(
            "users",
            id=outsider_id,
            google_sub=f"report-contract-{outsider_id}",
            email=f"{outsider_id}@example.test",
            display_name="다른 사용자",
            status="active",
            state_version=0,
        )
        owner = issue_session(unit_of_work, seeded["owner_id"])
        outsider = issue_session(unit_of_work, outsider_id)

    app = create_app(runtime.config)
    app.state.runtime = runtime
    routes = [
        "/workflows/{workflow_id}/runs",
        "/runs/{run_id}",
        "/reports/{report_id}/revisions",
        "/report-revisions/{revision_id}",
        "/report-revisions/{revision_id}/checks",
        "/report-revisions/{revision_id}/outputs",
        "/reports/{report_id}/approvals",
        "/report-revisions/{revision_id}/backups",
        "/report-revisions/{revision_id}/backup-checks",
    ]
    with TestClient(app) as client:
        for route in routes:
            path = "/api/v1" + route.format(**seeded)
            client.cookies.set("haejwo_session", owner)
            response = client.get(path)
            data = assert_success(route, "get", response)
            if route == "/runs/{run_id}":
                assert data["id"] == seeded["run_id"]
            if route == "/report-revisions/{revision_id}":
                assert data["id"] == seeded["revision_id"]
            if route == "/report-revisions/{revision_id}/outputs":
                assert {item["id"] for item in data["items"]} == {
                    output["id"] for output in outputs
                }

            client.cookies.set("haejwo_session", outsider)
            denied = client.get(path)
            assert_error(denied, 404, "RESOURCE_NOT_FOUND")

        edit_path = f"/api/v1/edits/{seeded['edit_id']}"
        assert_error(client.get(edit_path), 404, "RESOURCE_NOT_FOUND")
        headers = {
            "Origin": runtime.config.origin,
            "X-CSRF-Token": csrf(runtime.config.session_secret, outsider),
            "Idempotency-Key": str(uuid4()),
        }
        denied = client.put(
            edit_path + "/draft",
            json={
                "expected_revision_id": seeded["revision_id"],
                "expected_draft_version": 0,
                "draft": {
                    "title": "다른 사용자의 변경",
                    "body": seeded["body"],
                    "delivery_config": seeded["config"],
                },
            },
            headers=headers,
        )
        assert_error(denied, 404, "RESOURCE_NOT_FOUND")
        expected = {
            "expected_revision_id": seeded["revision_id"],
            "expected_draft_version": 0,
        }
        for action in ("heartbeat", "commit", "cancel"):
            headers["Idempotency-Key"] = str(uuid4())
            denied = client.post(
                edit_path + "/" + action, json=expected, headers=headers
            )
            assert_error(denied, 404, "RESOURCE_NOT_FOUND")
        headers["Idempotency-Key"] = str(uuid4())
        choice = client.post(
            edit_path + "/choice",
            json={"expected_draft_version": 0, "choice": "continue"},
            headers=headers,
        )
        assert_error(choice, 404, "RESOURCE_NOT_FOUND")
        headers["Idempotency-Key"] = str(uuid4())
        start = client.post(
            f"/api/v1/reports/{seeded['report_id']}/edits",
            json={
                "expected_revision_id": seeded["revision_id"],
                "observed_review_id": None,
                "observed_approval_id": None,
            },
            headers=headers,
        )
        assert_error(start, 404, "RESOURCE_NOT_FOUND")


def test_편집본_조회_저장_활동_취소와_이전_버전_충돌을_검증한다(review_http_case):
    runtime, seeded, _, _, _ = review_http_case
    with runtime.engine.begin() as connection:
        owner = issue_session(UnitOfWork(connection), seeded["owner_id"])
    app = create_app(runtime.config)
    app.state.runtime = runtime
    headers = {
        "Origin": runtime.config.origin,
        "X-CSRF-Token": csrf(runtime.config.session_secret, owner),
    }

    def request_headers():
        return {**headers, "Idempotency-Key": str(uuid4())}

    with TestClient(app) as client:
        client.cookies.set("haejwo_session", owner)
        path = f"/api/v1/edits/{seeded['edit_id']}"
        edit = assert_success("/edits/{edit_id}", "get", client.get(path))
        assert edit["draft_version"] == 0
        expected = {
            "expected_revision_id": seeded["revision_id"],
            "expected_draft_version": edit["draft_version"],
        }
        assert_error(
            client.post(path + "/commit", json=expected, headers=request_headers()),
            409,
            "NO_CHANGES",
        )
        assert_error(
            client.post(
                path + "/choice",
                json={"expected_draft_version": 0, "choice": "continue"},
                headers=request_headers(),
            ),
            409,
            "INVALID_STATE",
        )
        draft = {
            "title": "변경한 보고서",
            "body": seeded["body"],
            "delivery_config": seeded["config"],
        }
        saved = client.put(
            path + "/draft",
            json={**expected, "draft": draft},
            headers=request_headers(),
        )
        data = assert_success("/edits/{edit_id}/draft", "put", saved)
        assert data["draft_version"] == 1
        assert data["draft"]["title"] == draft["title"]

        checks = client.get(
            f"/api/v1/report-revisions/{seeded['revision_id']}/checks",
            params={"edit_session_id": seeded["edit_id"], "draft_version": 0},
        )
        assert_error(checks, 409, "DRAFT_VERSION_CONFLICT")

        stale = client.put(
            path + "/draft",
            json={**expected, "draft": draft},
            headers=request_headers(),
        )
        assert_error(stale, 409, "DRAFT_VERSION_CONFLICT")

        expected["expected_draft_version"] = 1
        heartbeat = client.post(
            path + "/heartbeat", json=expected, headers=request_headers()
        )
        assert_success("/edits/{edit_id}/heartbeat", "post", heartbeat)
        cancelled = client.post(
            path + "/cancel", json=expected, headers=request_headers()
        )
        assert (
            assert_success("/edits/{edit_id}/cancel", "post", cancelled)["status"]
            == "cancelled"
        )
        for action in ("heartbeat", "cancel"):
            assert_error(
                client.post(
                    path + "/" + action, json=expected, headers=request_headers()
                ),
                409,
                "INVALID_STATE",
            )
        assert_error(
            client.post(
                f"/api/v1/reports/{seeded['report_id']}/edits",
                json={
                    "expected_revision_id": str(uuid4()),
                    "observed_review_id": None,
                    "observed_approval_id": None,
                },
                headers=request_headers(),
            ),
            409,
            "REVISION_CONFLICT",
        )
        restarted = client.post(
            f"/api/v1/reports/{seeded['report_id']}/edits",
            json={
                "expected_revision_id": seeded["revision_id"],
                "observed_review_id": None,
                "observed_approval_id": None,
            },
            headers=request_headers(),
        )
        edit = assert_success("/reports/{report_id}/edits", "post", restarted, 201)
        assert edit["id"] != seeded["edit_id"]
        path = f"/api/v1/edits/{edit['id']}"
        expected["expected_draft_version"] = 0
        saved = client.put(
            path + "/draft",
            json={**expected, "draft": draft},
            headers=request_headers(),
        )
        assert (
            assert_success("/edits/{edit_id}/draft", "put", saved)["draft_version"] == 1
        )
        expected["expected_draft_version"] = 1
        commit_headers = request_headers()
        committed = client.post(path + "/commit", json=expected, headers=commit_headers)
        revision = assert_success("/edits/{edit_id}/commit", "post", committed, 201)
        assert revision["id"] != seeded["revision_id"]
        assert revision["title"] == draft["title"]
        replay = client.post(path + "/commit", json=expected, headers=commit_headers)
        assert (
            assert_success("/edits/{edit_id}/commit", "post", replay, 201)["id"]
            == revision["id"]
        )
