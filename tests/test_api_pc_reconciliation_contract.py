"""PC 저장 결과 대조의 HTTP 실행권과 무결성을 검증한다."""

from uuid import uuid4

from fastapi.testclient import TestClient

from app.main import create_app
from app.modules.auth.service import csrf, issue_session
from app.platform.database.store import UnitOfWork
from tests.api_contract_checks import assert_error, assert_success
from tests.test_report_edit_conflicts import _runtime

pytest_plugins = ("tests.test_pc_storage_reconciliation",)


def test_PC_저장_불명확_결과를_소유자_기기에서_대조한다(
    pc_storage_case, postgres_database_url, tmp_path
):
    engine, case = pc_storage_case
    runtime = _runtime(tmp_path / "runtime", postgres_database_url)
    app = create_app(runtime.config)
    app.state.runtime = runtime
    with engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        sessions = {
            role: issue_session(unit_of_work, case["ids"][role])
            for role in ("author", "outsider")
        }

    def headers(session):
        return {
            "Origin": runtime.config.origin,
            "X-CSRF-Token": csrf(runtime.config.session_secret, session),
            "Idempotency-Key": str(uuid4()),
        }

    body = {"resolution": "request_reconciliation", "reason": "저장 결과 확인"}
    reconcile_path = f"/api/v1/jobs/{case['job']['id']}/reconcile"
    with TestClient(app) as client:
        outsider = sessions["outsider"]
        client.cookies.set("haejwo_session", outsider)
        assert_error(
            client.post(reconcile_path, json=body, headers=headers(outsider)),
            404,
            "RESOURCE_NOT_FOUND",
        )
        owner = sessions["author"]
        client.cookies.set("haejwo_session", owner)
        response = client.post(reconcile_path, json=body, headers=headers(owner))
        job = assert_success("/jobs/{job_id}/reconcile", "post", response, 202)
        assert job["status"] == "unknown"
        with engine.begin() as connection:
            unit_of_work = UnitOfWork(connection)
            check = unit_of_work.one(
                "pc_commands", job_id=case["job"]["id"], action="check"
            )
            assert check is not None
        path = f"/api/v1/pc-commands/{check['id']}"
        client.cookies.set("haejwo_session", outsider)
        assert_error(
            client.post(
                path + "/claim",
                json={"device_id": case["device"]["id"]},
                headers=headers(outsider),
            ),
            404,
            "RESOURCE_NOT_FOUND",
        )
        client.cookies.set("haejwo_session", owner)
        claim = client.post(
            path + "/claim",
            json={"device_id": case["device"]["id"]},
            headers=headers(owner),
        )
        acquired = assert_success("/pc-commands/{command_id}/claim", "post", claim)
        assert_error(
            client.post(
                path + "/claim",
                json={"device_id": case["device"]["id"]},
                headers=headers(owner),
            ),
            409,
            "PC_COMMAND_CONFLICT",
        )
        result = {
            "device_id": case["device"]["id"],
            "claim_token": acquired["claim_token"],
            "outcome": "succeeded",
            "files": [
                {
                    "relative_locator": case["target"]["relative_locator"],
                    "filename": "approved.pdf",
                    "modified_at": "2026-12-01T00:00:00Z",
                    "sha256": case["digest"],
                    "size_bytes": case["size"],
                }
            ],
        }
        assert_error(
            client.post(
                path + "/result",
                json={**result, "claim_token": "wrong-token"},
                headers=headers(owner),
            ),
            409,
            "PC_COMMAND_CONFLICT",
        )
        client.cookies.set("haejwo_session", outsider)
        assert_error(
            client.post(path + "/result", json=result, headers=headers(outsider)),
            404,
            "RESOURCE_NOT_FOUND",
        )
        client.cookies.set("haejwo_session", owner)
        response = client.post(path + "/result", json=result, headers=headers(owner))
        assert_success("/pc-commands/{command_id}/result", "post", response)
        assert_error(
            client.post(reconcile_path, json=body, headers=headers(owner)),
            409,
            "INVALID_STATE",
        )
        with engine.begin() as connection:
            unit_of_work = UnitOfWork(connection)
            assert unit_of_work.get("jobs", case["job"]["id"])["status"] == "succeeded"
            assert (
                unit_of_work.get("storage_items", case["item"]["id"])["verified_sha256"]
                == case["digest"]
            )
            commands = unit_of_work.rows("pc_commands", job_id=case["job"]["id"])
            assert not [
                command
                for command in commands
                if command["action"] == "write" and command["status"] == "pending"
            ]
