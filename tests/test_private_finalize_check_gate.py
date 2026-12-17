"""개인 확정과 최초 검수 Job의 실제 상태 전이를 기록한다."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import sleep

import pytest

from app.core.exceptions import AppError
from app.modules.report.service import _is_initial_check, fail_check_for_limit
from app.platform.database.store import UnitOfWork
from app.use_cases.personal_completion import _has_successful_initial_check
from app.workers.engine import execute as execute_job
from tests import personal_report_helpers as completion_tests

pytest_plugins = ("tests.test_company_workflows",)


@pytest.mark.parametrize("template_key", tuple(completion_tests.NATIVE_TEMPLATES))
def test_개인_확정전_최초검수_상태와_버전연결을_확인한다(
    company_case, monkeypatch, template_key
):
    request, ids, runtime = company_case
    completion_tests.seed_catalog(runtime)
    original_execute = completion_tests.execute

    def leave_initial_check_pending(runtime, job_id):
        with runtime.engine.begin() as connection:
            job = UnitOfWork(connection).get("jobs", job_id)
        if job["kind"] == "check_report":
            return True
        return original_execute(runtime, job_id)

    monkeypatch.setattr(completion_tests, "execute", leave_initial_check_pending)
    _, template_version = completion_tests.NATIVE_TEMPLATES[template_key]
    with runtime.engine.begin() as connection:
        template = UnitOfWork(connection).one(
            "report_templates", template_key=template_key, version=template_version
        )

    work, report_id, revision = completion_tests.create_personal_report(
        request, runtime, template["id"], ids["alice"]
    )
    pending_check = None
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        pending_check = u.one("jobs", run_id=work["run"]["id"], kind="check_report")
        assert pending_check["status"] == "pending"
        assert pending_check["attempt_count"] == 0

    latest_revision = completion_tests.write_direct_content(
        request, runtime, report_id, revision, template_key
    )
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        revisions = u.rows("report_revisions", report_id=report_id)
        revision_checks = {
            item["id"]: u.rows("report_checks", revision_id=item["id"])
            for item in revisions
        }
        saved_job = u.get("jobs", pending_check["id"])
        assert saved_job["input_ref"] == {}
        assert all(not checks for checks in revision_checks.values())

    run = request("alice", "GET", f"/runs/{work['run']['id']}").json()["data"]
    result = request(
        "alice",
        "POST",
        f"/reports/{report_id}/finalize",
        json={
            "run_id": work["run"]["id"],
            "expected_revision_id": latest_revision["id"],
            "expected_state_version": run["state_version"],
        },
    )
    assert result.status_code == 409, result.text
    assert result.json()["error"]["code"] == "INVALID_STATE"

    assert execute_job(runtime, pending_check["id"])
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        succeeded_check = u.get("jobs", pending_check["id"])
        assert succeeded_check["status"] == "succeeded"
        report_check = u.one("report_checks", job_id=pending_check["id"])
        assert report_check["kind"] == "initial"
        assert _has_successful_initial_check(
            u,
            report_id,
            u.get("report_revisions", latest_revision["id"]),
            work["run"]["id"],
        )

    run = request("alice", "GET", f"/runs/{work['run']['id']}").json()["data"]
    result = request(
        "alice",
        "POST",
        f"/reports/{report_id}/finalize",
        json={
            "run_id": work["run"]["id"],
            "expected_revision_id": latest_revision["id"],
            "expected_state_version": run["state_version"],
        },
    )
    assert result.status_code == 201, result.text


@pytest.mark.parametrize("template_key", tuple(completion_tests.NATIVE_TEMPLATES))
def test_최초검수는_생성버전에_연결되고_편집버전은_부모를_유지한다(
    company_case, template_key
):
    request, ids, runtime = company_case
    completion_tests.seed_catalog(runtime)
    _, template_version = completion_tests.NATIVE_TEMPLATES[template_key]
    with runtime.engine.begin() as connection:
        template = UnitOfWork(connection).one(
            "report_templates", template_key=template_key, version=template_version
        )

    work, report_id, generated_revision = completion_tests.create_personal_report(
        request, runtime, template["id"], ids["alice"]
    )
    edited_revision = completion_tests.write_direct_content(
        request, runtime, report_id, generated_revision, template_key
    )

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        generated_checks = u.rows("report_checks", revision_id=generated_revision["id"])
        assert any(
            check["kind"] == "initial" and check["status"] == "succeeded"
            for check in generated_checks
        )
        latest = u.get("report_revisions", edited_revision["id"])
        assert latest["parent_revision_id"] == generated_revision["id"]
        assert u.rows("report_checks", revision_id=latest["id"]) == []
        check_job = u.one("jobs", run_id=work["run"]["id"], kind="check_report")
        assert check_job["status"] == "succeeded"


@pytest.mark.parametrize(
    "mutation",
    (
        "cycle",
        "cycle_after_success",
        "unrelated_job",
        "failed_check",
        "unknown_metadata",
    ),
)
def test_최초검수_계보가_불완전하거나_성공하지_않으면_개인확정을_거부한다(
    company_case, mutation, template_key="weekly_report"
):
    request, ids, runtime = company_case
    completion_tests.seed_catalog(runtime)
    _, template_version = completion_tests.NATIVE_TEMPLATES[template_key]
    with runtime.engine.begin() as connection:
        template = UnitOfWork(connection).one(
            "report_templates", template_key=template_key, version=template_version
        )
    work, report_id, generated_revision = completion_tests.create_personal_report(
        request, runtime, template["id"], ids["alice"]
    )
    latest_revision = completion_tests.write_direct_content(
        request, runtime, report_id, generated_revision, template_key
    )
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        job = u.one("jobs", run_id=work["run"]["id"], kind="check_report")
        check = u.one("report_checks", job_id=job["id"])
        if mutation == "cycle":
            u.change(
                "report_revisions",
                {"id": latest_revision["id"]},
                parent_revision_id=latest_revision["id"],
            )
        elif mutation == "cycle_after_success":
            u.change(
                "report_revisions",
                {"id": generated_revision["id"]},
                parent_revision_id=generated_revision["id"],
            )
        elif mutation == "unrelated_job":
            u.change("jobs", {"id": job["id"]}, run_id=None)
        elif mutation == "unknown_metadata":
            u.change("jobs", {"id": job["id"]}, input_ref={"unknown": True})
        else:
            u.change("report_checks", {"id": check["id"]}, status="failed")
            u.change("jobs", {"id": job["id"]}, status="failed")

    run = request("alice", "GET", f"/runs/{work['run']['id']}").json()["data"]
    response = request(
        "alice",
        "POST",
        f"/reports/{report_id}/finalize",
        json={
            "run_id": work["run"]["id"],
            "expected_revision_id": latest_revision["id"],
            "expected_state_version": run["state_version"],
        },
    )
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "INVALID_STATE"


@pytest.mark.parametrize(
    ("input_ref", "expected"),
    (
        ({}, True),
        (None, False),
        ({"unknown": True}, False),
        ({"auto_review": True}, False),
        ({"section_ids": []}, False),
    ),
)
def test_최초검수는_등록시_고정된_빈입력만_인정한다(input_ref, expected):
    assert _is_initial_check(input_ref) is expected


def test_한도초과검수기록은_실행이없는작업을_거부한다(company_case, monkeypatch):
    request, ids, runtime = company_case
    completion_tests.seed_catalog(runtime)
    original_execute = completion_tests.execute

    def leave_check_pending(runtime, job_id):
        with runtime.engine.begin() as connection:
            job = UnitOfWork(connection).get("jobs", job_id)
        if job["kind"] == "check_report":
            return True
        return original_execute(runtime, job_id)

    monkeypatch.setattr(completion_tests, "execute", leave_check_pending)
    template_key = "weekly_report"
    _, template_version = completion_tests.NATIVE_TEMPLATES[template_key]
    with runtime.engine.begin() as connection:
        template = UnitOfWork(connection).one(
            "report_templates", template_key=template_key, version=template_version
        )
    work, _, _ = completion_tests.create_personal_report(
        request, runtime, template["id"], ids["alice"]
    )

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        job = u.one("jobs", run_id=work["run"]["id"], kind="check_report")
        malformed_job = {**job, "run_id": "00000000-0000-0000-0000-000000000000"}
        with pytest.raises(AppError) as error:
            fail_check_for_limit(u, malformed_job, "AI_INPUT_LIMIT")
        assert error.value.info["code"] == "RESOURCE_NOT_FOUND"
        assert u.one("report_checks", job_id=job["id"]) is None


def test_검수와_개인확정이_경합하면_검수커밋후_확정한다(company_case, monkeypatch):
    request, ids, runtime = company_case
    completion_tests.seed_catalog(runtime)
    original_execute = completion_tests.execute

    def keep_check_pending(runtime, job_id):
        with runtime.engine.begin() as connection:
            job = UnitOfWork(connection).get("jobs", job_id)
        if job["kind"] == "check_report":
            return True
        return original_execute(runtime, job_id)

    monkeypatch.setattr(completion_tests, "execute", keep_check_pending)
    with runtime.engine.begin() as connection:
        template = UnitOfWork(connection).one(
            "report_templates", template_key="weekly_report", version=3
        )
    work, report_id, generated_revision = completion_tests.create_personal_report(
        request, runtime, template["id"], ids["alice"]
    )
    latest_revision = completion_tests.write_direct_content(
        request, runtime, report_id, generated_revision, "weekly_report"
    )
    with runtime.engine.begin() as connection:
        job = UnitOfWork(connection).one(
            "jobs", run_id=work["run"]["id"], kind="check_report"
        )

    import app.modules.report.service as report_service

    original_resume = report_service.resume_editing
    check_holds_run_lock = Event()
    allow_check_commit = Event()

    def pause_before_check_transaction_commits(u, run_id):
        result = original_resume(u, run_id)
        check_holds_run_lock.set()
        assert allow_check_commit.wait(10)
        return result

    monkeypatch.setattr(
        report_service, "resume_editing", pause_before_check_transaction_commits
    )
    with ThreadPoolExecutor(max_workers=2) as executor:
        check_result = executor.submit(execute_job, runtime, job["id"])
        assert check_holds_run_lock.wait(10)
        run = request("alice", "GET", f"/runs/{work['run']['id']}").json()["data"]
        finalize_result = executor.submit(
            request,
            "alice",
            "POST",
            f"/reports/{report_id}/finalize",
            json={
                "run_id": work["run"]["id"],
                "expected_revision_id": latest_revision["id"],
                "expected_state_version": run["state_version"],
            },
        )
        sleep(0.2)
        assert not finalize_result.done()
        allow_check_commit.set()
        assert check_result.result(timeout=10)
        response = finalize_result.result(timeout=10)
    assert response.status_code == 201, response.text


def test_복원으로_시작한_개인업무는_기존완료경로를_유지한다(company_case):
    request, ids, runtime = company_case
    completion_tests.seed_catalog(runtime)
    with runtime.engine.begin() as connection:
        template = UnitOfWork(connection).one(
            "report_templates", template_key="weekly_report", version=3
        )
    work, report_id, generated_revision = completion_tests.create_personal_report(
        request, runtime, template["id"], ids["alice"]
    )
    source_revision = completion_tests.write_direct_content(
        request, runtime, report_id, generated_revision, "weekly_report"
    )
    completion_tests._call(request, "POST", f"/runs/{work['run']['id']}/end", 200)
    restored = completion_tests._call(
        request,
        "POST",
        f"/reports/{report_id}/restore",
        201,
        json={
            "source_version_id": source_revision["id"],
            "expected_latest_id": source_revision["id"],
        },
    )
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        restored_revision = u.get("report_revisions", restored["id"])
        restored_run = u.get("workflow_runs", restored_revision["run_id"])
        assert restored_run["kind"] == "restore"
        assert not u.rows("jobs", run_id=restored_run["id"], kind="check_report")

    run = request("alice", "GET", f"/runs/{restored_run['id']}").json()["data"]
    finalized = completion_tests._call(
        request,
        "POST",
        f"/reports/{report_id}/finalize",
        201,
        json={
            "run_id": restored_run["id"],
            "expected_revision_id": restored_revision["id"],
            "expected_state_version": run["state_version"],
        },
    )
    assert finalized["revision_id"] == restored_revision["id"]
