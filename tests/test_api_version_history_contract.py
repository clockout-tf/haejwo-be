"""문서·보고서 버전 비교와 복원의 HTTP 계약을 검증한다."""

from uuid import uuid4

from fastapi.testclient import TestClient

from app.main import create_app
from app.modules.auth.service import csrf, issue_session
from app.platform.database.store import UnitOfWork
from tests.api_contract_checks import assert_error, assert_success
from tests.test_report_edit_conflicts import _runtime

pytest_plugins = ("tests.test_version_history",)


def test_버전_비교와_복원은_소유자에게만_허용되고_승인본을_유지한다(
    history_case, postgres_database_url, tmp_path
):
    case = history_case
    runtime = _runtime(tmp_path / "runtime", postgres_database_url)
    runtime.storage = case["storage"]
    app = create_app(runtime.config)
    app.state.runtime = runtime
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        owner = issue_session(unit_of_work, case["owner"])
        outsider = issue_session(unit_of_work, case["outsider"])

    def headers(session, *, key=None):
        return {
            "Origin": runtime.config.origin,
            "X-CSRF-Token": csrf(runtime.config.session_secret, session),
            "Idempotency-Key": key or str(uuid4()),
        }

    with TestClient(app) as client:
        client.cookies.set("haejwo_session", outsider)
        other_documents = assert_success(
            "/documents", "get", client.get("/api/v1/documents")
        )
        assert case["doc_id"] not in {item["id"] for item in other_documents["items"]}
        client.cookies.set("haejwo_session", owner)
        own_documents = assert_success(
            "/documents", "get", client.get("/api/v1/documents")
        )
        assert case["doc_id"] in {item["id"] for item in own_documents["items"]}
        for resource, resource_id, versions in (
            ("documents", case["doc_id"], [row["id"] for row in case["doc_versions"]]),
            ("reports", case["report_id"], case["revision_ids"]),
        ):
            base = f"/api/v1/{resource}/{resource_id}"
            route = f"/{resource}/{{{'document_id' if resource == 'documents' else 'report_id'}}}"
            query = {"left_id": versions[0], "right_id": versions[1]}
            diff = client.get(base + "/diff", params=query)
            changes = assert_success(route + "/diff", "get", diff)
            assert any(
                "120" in change.get("after", "") for change in changes["changes"]
            )

            restore_body = {
                "source_version_id": versions[0],
                "expected_latest_id": versions[1],
            }
            client.cookies.set("haejwo_session", outsider)
            assert_error(
                client.get(base + "/diff", params=query), 404, "RESOURCE_NOT_FOUND"
            )
            denied = client.post(
                base + "/restore", json=restore_body, headers=headers(outsider)
            )
            assert_error(denied, 404, "RESOURCE_NOT_FOUND")

            client.cookies.set("haejwo_session", owner)
            restored = client.post(
                base + "/restore", json=restore_body, headers=headers(owner)
            )
            version = assert_success(route + "/restore", "post", restored, 201)
            assert version["version_no"] == 3
            stale = client.post(
                base + "/restore", json=restore_body, headers=headers(owner)
            )
            assert_error(stale, 409, "REVISION_CONFLICT")

        track_path = f"/api/v1/documents/{case['doc_id']}/tracking"
        client.cookies.set("haejwo_session", outsider)
        denied = client.patch(
            track_path, json={"tracked": False}, headers=headers(outsider)
        )
        assert_error(denied, 404, "RESOURCE_NOT_FOUND")
        client.cookies.set("haejwo_session", owner)
        tracking_key = str(uuid4())
        stopped = client.patch(
            track_path,
            json={"tracked": False},
            headers=headers(owner, key=tracking_key),
        )
        result = assert_success("/documents/{document_id}/tracking", "patch", stopped)
        assert result["tracked"] is False
        tracking_conflict = client.patch(
            track_path,
            json={"tracked": True},
            headers=headers(owner, key=tracking_key),
        )
        assert_error(tracking_conflict, 409, "IDEMPOTENCY_CONFLICT")

    with case["engine"].begin() as connection:
        approval = UnitOfWork(connection).get("approvals", case["approval_id"])
        assert approval["snapshot"] == case["approval_snapshot"]
        assert approval["revision_id"] == case["revision_ids"][0]
