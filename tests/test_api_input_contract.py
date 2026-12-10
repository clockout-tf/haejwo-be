"""직접 자료 선택과 파일 연결의 HTTP 계약을 검증한다."""

from hashlib import sha256
from uuid import uuid4

from fastapi.testclient import TestClient

from app.main import create_app
from app.modules.auth.service import csrf, issue_session
from app.platform.database.store import UnitOfWork
from app.workers.engine import execute as execute_job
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
        completed_data = assert_success(
            "/runs/{run_id}/input-selection/complete", "post", completed
        )
        assert completed_data["input_ready"] is False
        assert completed_data["input_modes"] == ["direct"]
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


def test_업무_시작과_선택_종료후_사용자_기본값이_변경돼도_실행_입력_방식은_유지된다(
    input_case, postgres_database_url, tmp_path
):
    case = input_case
    runtime = _runtime(tmp_path / "runtime", postgres_database_url)
    runtime.storage = case["storage"]
    app = create_app(runtime.config)
    app.state.runtime = runtime
    with case["engine"].begin() as connection:
        owner = issue_session(UnitOfWork(connection), case["ids"]["reviewer"])

    def headers():
        return {
            "Origin": runtime.config.origin,
            "X-CSRF-Token": csrf(runtime.config.session_secret, owner),
            "Idempotency-Key": str(uuid4()),
        }

    start_body = {
        "template_id": case["ids"]["template"],
        "input_modes": ["recording", "direct"],
        "source_ids": [],
    }
    with TestClient(app) as client:
        client.cookies.set("haejwo_session", owner)
        started = client.post("/api/v1/workflows", json=start_body, headers=headers())
        started_data = assert_success("/workflows", "post", started, 201)
        run_id = started_data["run"]["id"]
        assert started_data["run"]["input_modes"] == ["recording", "direct"]

        selected = client.post(
            f"/api/v1/runs/{run_id}/inputs",
            json={"source_kind": "direct", "client_filename": "자료.txt"},
            headers=headers(),
        )
        assert_success("/runs/{run_id}/inputs", "post", selected, 201)

        completed = client.post(
            f"/api/v1/runs/{run_id}/input-selection/complete",
            json={"input_modes": ["direct"]},
            headers=headers(),
        )
        completed_data = assert_success(
            "/runs/{run_id}/input-selection/complete", "post", completed
        )
        assert completed_data["input_modes"] == ["direct"]

        current_settings = assert_success(
            "/settings", "get", client.get("/api/v1/settings")
        )
        changed_defaults = {
            **current_settings["defaults"],
            "input_modes": ["recording"],
        }
        updated_settings = client.patch(
            "/api/v1/settings",
            json={
                "expected_settings_version": current_settings["settings_version"],
                "defaults": changed_defaults,
            },
            headers=headers(),
        )
        updated_data = assert_success("/settings", "patch", updated_settings)
        assert updated_data["defaults"]["input_modes"] == ["recording"]

        current_run = assert_success(
            "/runs/{run_id}", "get", client.get(f"/api/v1/runs/{run_id}")
        )
        assert current_run["input_modes"] == ["direct"]


def test_실행_상태와_이력은_저장된_입력_방식을_반환한다(
    input_case, postgres_database_url, tmp_path
):
    case = input_case
    runtime = _runtime(tmp_path / "runtime", postgres_database_url)
    runtime.storage = case["storage"]
    app = create_app(runtime.config)
    app.state.runtime = runtime
    run_id = case["run"]["id"]
    workflow_id = case["workflow"]["id"]
    expected_modes = ["recording", "automatic"]

    with case["engine"].begin() as connection:
        unit_of_work = UnitOfWork(connection)
        run = unit_of_work.get("workflow_runs", run_id)
        unit_of_work.change(
            "workflow_runs",
            {"id": run_id},
            settings_snapshot={
                **run["settings_snapshot"],
                "input_modes": expected_modes,
            },
        )
        owner = issue_session(unit_of_work, case["ids"]["author"])

    with TestClient(app) as client:
        client.cookies.set("haejwo_session", owner)
        current = assert_success(
            "/runs/{run_id}",
            "get",
            client.get(f"/api/v1/runs/{run_id}"),
        )
        history = assert_success(
            "/workflows/{workflow_id}/runs",
            "get",
            client.get(f"/api/v1/workflows/{workflow_id}/runs"),
        )

    assert current["input_modes"] == expected_modes
    listed_run = next(row for row in history["items"] if row["id"] == run_id)
    assert listed_run["input_modes"] == expected_modes


def test_파일명제어문자와_위장파일을_거부하고_한글파일은_처리한다(
    input_case, postgres_database_url, tmp_path
):
    case = input_case
    runtime = _runtime(tmp_path / "runtime", postgres_database_url)
    runtime.storage = case["storage"]
    app = create_app(runtime.config)
    app.state.runtime = runtime
    with case["engine"].begin() as connection:
        owner = issue_session(UnitOfWork(connection), case["ids"]["author"])

    def headers():
        return {
            "Origin": runtime.config.origin,
            "X-CSRF-Token": csrf(runtime.config.session_secret, owner),
            "Idempotency-Key": str(uuid4()),
        }

    run_id = case["run"]["id"]
    with TestClient(app, raise_server_exceptions=False) as client:
        client.cookies.set("haejwo_session", owner)
        for filename in ("자료\x00.txt", "자료\r\n.txt"):
            assert_error(
                client.post(
                    f"/api/v1/runs/{run_id}/inputs",
                    json={"source_kind": "direct", "client_filename": filename},
                    headers=headers(),
                ),
                422,
                "VALIDATION_ERROR",
            )
            assert_error(
                client.post(
                    "/api/v1/uploads",
                    json={
                        "purpose": "input",
                        "filename": filename,
                        "media_type": "text/plain",
                        "size_bytes": 1,
                        "sha256": sha256(b"x").hexdigest(),
                        "run_id": run_id,
                    },
                    headers=headers(),
                ),
                422,
                "VALIDATION_ERROR",
            )

        def upload_and_process(filename, media_type, content):
            selected = assert_success(
                "/runs/{run_id}/inputs",
                "post",
                client.post(
                    f"/api/v1/runs/{run_id}/inputs",
                    json={"source_kind": "direct", "client_filename": filename},
                    headers=headers(),
                ),
                201,
            )
            reserved = assert_success(
                "/uploads",
                "post",
                client.post(
                    "/api/v1/uploads",
                    json={
                        "purpose": "input",
                        "filename": filename,
                        "media_type": media_type,
                        "size_bytes": len(content),
                        "sha256": sha256(content).hexdigest(),
                        "run_id": run_id,
                        "input_id": selected["id"],
                    },
                    headers=headers(),
                ),
                201,
            )
            assert_success(
                "/uploads/{upload_id}/content",
                "put",
                client.put(
                    f"/api/v1/uploads/{reserved['id']}/content",
                    content=content,
                    headers={
                        **headers(),
                        "Content-Type": "application/octet-stream",
                    },
                ),
            )
            attached = assert_success(
                "/inputs/{input_id}/upload",
                "post",
                client.post(
                    f"/api/v1/inputs/{selected['id']}/upload",
                    json={"upload_id": reserved["id"]},
                    headers=headers(),
                ),
                202,
            )
            with case["engine"].begin() as connection:
                job = UnitOfWork(connection).one(
                    "jobs", kind="extract_document", target_id=selected["id"]
                )
            return selected, attached, job

        disguised, _, disguised_job = upload_and_process(
            "위장.pdf", "application/pdf", b"not a PDF document"
        )
        assert not execute_job(runtime, disguised_job["id"])
        with case["engine"].begin() as connection:
            failed = UnitOfWork(connection).get("input_items", disguised["id"])
            assert failed["status"] == "failed"
            assert failed["error_code"] == "EXTRACTION_FAILED"

        valid, attached, valid_job = upload_and_process(
            "회의 자료.txt", "text/plain", "정상 한글 문서".encode()
        )
        assert attached["status"] == "acquiring"
        assert execute_job(runtime, valid_job["id"])
        with case["engine"].begin() as connection:
            extracted = UnitOfWork(connection).get("input_items", valid["id"])
            assert extracted["status"] == "valid"
            version = UnitOfWork(connection).get(
                "document_versions", extracted["document_version_id"]
            )
            assert version["extracted_text"] == "정상 한글 문서"
