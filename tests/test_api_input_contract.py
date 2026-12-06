"""직접 자료 선택과 파일 연결의 HTTP 계약을 검증한다."""

from hashlib import sha256
from uuid import uuid4

from fastapi.testclient import TestClient

from app.main import create_app
from app.modules.auth.service import csrf, issue_session
from app.platform.database.store import UnitOfWork
from tests.api_contract_checks import assert_error, assert_success
from tests.test_report_edit_conflicts import _runtime

pytest_plugins = ("tests.test_input_readiness",)


def test_직접_자료_선택과_파일_연결_후_제외하면_생성을_시작하지_않는다(
    input_case, postgres_database_url, tmp_path
):
    case = input_case
    runtime = _runtime(tmp_path / "runtime", postgres_database_url)
    runtime.storage = case["storage"]
    app = create_app(runtime.config)
    app.state.runtime = runtime
    with case["engine"].begin() as connection:
        unit_of_work = UnitOfWork(connection)
        owner = issue_session(unit_of_work, case["ids"]["author"])
        outsider = issue_session(unit_of_work, case["ids"]["outsider"])

    def headers(session):
        return {
            "Origin": runtime.config.origin,
            "X-CSRF-Token": csrf(runtime.config.session_secret, session),
            "Idempotency-Key": str(uuid4()),
        }

    run_id = case["run"]["id"]
    select_path = f"/api/v1/runs/{run_id}/inputs"
    selection = {"source_kind": "direct", "client_filename": "자료.txt"}
    with TestClient(app) as client:
        client.cookies.set("haejwo_session", outsider)
        other_workflows = assert_success(
            "/workflows", "get", client.get("/api/v1/workflows")
        )
        assert case["workflow"]["id"] not in {
            item["id"] for item in other_workflows["items"]
        }
        denied = client.post(select_path, json=selection, headers=headers(outsider))
        assert_error(denied, 404, "RESOURCE_NOT_FOUND")
        client.cookies.set("haejwo_session", owner)
        own_workflows = assert_success(
            "/workflows", "get", client.get("/api/v1/workflows")
        )
        assert case["workflow"]["id"] in {item["id"] for item in own_workflows["items"]}
        selected = client.post(select_path, json=selection, headers=headers(owner))
        item = assert_success("/runs/{run_id}/inputs", "post", selected, 201)
        assert item["status"] == "selected"
        inputs = assert_success("/runs/{run_id}/inputs", "get", client.get(select_path))
        assert item["id"] in {entry["id"] for entry in inputs["items"]}

        content = "직접 입력 자료".encode()
        reserved = client.post(
            "/api/v1/uploads",
            json={
                "purpose": "input",
                "filename": selection["client_filename"],
                "media_type": "text/plain",
                "size_bytes": len(content),
                "sha256": sha256(content).hexdigest(),
                "run_id": run_id,
                "input_id": item["id"],
            },
            headers=headers(owner),
        )
        upload = assert_success("/uploads", "post", reserved, 201)
        assert_error(
            client.post(
                f"/api/v1/inputs/{item['id']}/upload",
                json={"upload_id": upload["id"]},
                headers=headers(owner),
            ),
            409,
            "INVALID_STATE",
        )
        sent = client.put(
            f"/api/v1/uploads/{upload['id']}/content",
            content=content,
            headers={**headers(owner), "Content-Type": "application/octet-stream"},
        )
        assert_success("/uploads/{upload_id}/content", "put", sent)
        client.cookies.set("haejwo_session", outsider)
        assert_error(
            client.post(
                f"/api/v1/inputs/{item['id']}/upload",
                json={"upload_id": upload["id"]},
                headers=headers(outsider),
            ),
            404,
            "RESOURCE_NOT_FOUND",
        )
        assert_error(
            client.post(
                f"/api/v1/runs/{run_id}/input-selection/complete",
                json={"input_modes": ["direct"]},
                headers=headers(outsider),
            ),
            404,
            "RESOURCE_NOT_FOUND",
        )
        assert_error(
            client.post(
                f"/api/v1/inputs/{item['id']}/actions",
                json={"action": "exclude"},
                headers=headers(outsider),
            ),
            404,
            "RESOURCE_NOT_FOUND",
        )
        client.cookies.set("haejwo_session", owner)
        attached = client.post(
            f"/api/v1/inputs/{item['id']}/upload",
            json={"upload_id": upload["id"]},
            headers=headers(owner),
        )
        assert (
            assert_success("/inputs/{input_id}/upload", "post", attached, 202)["status"]
            == "acquiring"
        )
        completed = client.post(
            f"/api/v1/runs/{run_id}/input-selection/complete",
            json={"input_modes": ["direct"]},
            headers=headers(owner),
        )
        assert (
            assert_success(
                "/runs/{run_id}/input-selection/complete", "post", completed
            )["input_ready"]
            is False
        )
        excluded = client.post(
            f"/api/v1/inputs/{item['id']}/actions",
            json={"action": "exclude"},
            headers=headers(owner),
        )
        assert (
            assert_success("/inputs/{input_id}/actions", "post", excluded)["status"]
            == "excluded"
        )
        with case["engine"].begin() as connection:
            unit_of_work = UnitOfWork(connection)
            assert (
                len(unit_of_work.rows("jobs", kind="extract_document", run_id=run_id))
                == 1
            )
            assert (
                unit_of_work.rows("jobs", kind="generate_report", run_id=run_id) == []
            )
            unit_of_work.change(
                "workflow_runs", {"id": run_id}, generation_input_snapshot={}
            )
        for path, body in (
            (select_path, selection),
            (
                f"/api/v1/runs/{run_id}/input-selection/complete",
                {"input_modes": ["direct"]},
            ),
            (f"/api/v1/inputs/{item['id']}/actions", {"action": "exclude"}),
            (
                f"/api/v1/inputs/{item['id']}/failure",
                {"error_code": "SOURCE_COLLECTION_FAILED"},
            ),
        ):
            assert_error(
                client.post(path, json=body, headers=headers(owner)),
                409,
                "INVALID_STATE",
            )
