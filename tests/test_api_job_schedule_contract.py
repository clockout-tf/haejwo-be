"""작업 재시도와 예정 회차 취소의 HTTP 계약을 검증한다."""

from uuid import uuid4

from fastapi.testclient import TestClient

from app.core.exceptions import AppError
from app.modules.auth.service import csrf, issue_session
from app.modules.workflow import register_job
from app.platform.database.store import UnitOfWork
from tests.api_contract_checks import assert_error, assert_success
from tests.test_schedule_occurrences import _pending_template_race

pytest_plugins = ("tests.test_security_boundaries",)


def test_실패_작업은_소유자만_재시도하고_예정_회차를_취소한다(clients):
    app, runtime, ids = clients
    user, schedule, _, occurrence, _, _ = _pending_template_race(runtime.engine)
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        unit_of_work.change(
            "schedules",
            {"id": schedule["id"]},
            settings_ref={
                **schedule["config"]["defaults"],
                "recipients": [],
                "output_source_ids": [],
            },
        )
        owner = issue_session(unit_of_work, user["id"])
        outsider = issue_session(unit_of_work, ids["outsider"])
        job = register_job(unit_of_work, "prepare_backup", str(uuid4()), user["id"])
        error = AppError("INTEGRATION_UNAVAILABLE", 503, retryable=True)
        unit_of_work.change(
            "jobs",
            {"id": job["id"]},
            status="failed",
            error_code=error.info["code"],
            error_info=error.info,
        )

    def headers(session):
        return {
            "Origin": runtime.config.origin,
            "X-CSRF-Token": csrf(runtime.config.session_secret, session),
            "Idempotency-Key": str(uuid4()),
        }

    with TestClient(app) as client:
        client.cookies.set("haejwo_session", outsider)
        retry_path = f"/api/v1/jobs/{job['id']}/retry"
        cancel_path = f"/api/v1/occurrences/{occurrence['id']}/cancel"
        occurrences_path = f"/api/v1/schedules/{occurrence['schedule_id']}/occurrences"
        other_schedules = assert_success(
            "/schedules", "get", client.get("/api/v1/schedules")
        )
        assert schedule["id"] not in {item["id"] for item in other_schedules["items"]}
        assert_error(client.get(occurrences_path), 404, "RESOURCE_NOT_FOUND")
        assert_error(
            client.post(retry_path, json={}, headers=headers(outsider)),
            404,
            "RESOURCE_NOT_FOUND",
        )
        assert_error(
            client.post(cancel_path, json={}, headers=headers(outsider)),
            404,
            "RESOURCE_NOT_FOUND",
        )
        client.cookies.set("haejwo_session", owner)
        own_schedules = assert_success(
            "/schedules", "get", client.get("/api/v1/schedules")
        )
        assert schedule["id"] in {item["id"] for item in own_schedules["items"]}
        occurrences = assert_success(
            "/schedules/{schedule_id}/occurrences", "get", client.get(occurrences_path)
        )
        assert occurrence["id"] in {item["id"] for item in occurrences["items"]}
        retried = client.post(retry_path, json={}, headers=headers(owner))
        result = assert_success("/jobs/{job_id}/retry", "post", retried, 202)
        assert result["status"] == "pending"
        again = client.post(retry_path, json={}, headers=headers(owner))
        assert_error(again, 409, "JOB_NOT_RETRYABLE")
        cancelled = client.post(cancel_path, json={}, headers=headers(owner))
        assert (
            assert_success("/occurrences/{occurrence_id}/cancel", "post", cancelled)[
                "status"
            ]
            == "cancelled"
        )
        again = client.post(cancel_path, json={}, headers=headers(owner))
        assert_error(again, 409, "INVALID_STATE")
