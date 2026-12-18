"""회사 보고서 재검수의 권한과 최신 초안 경계를 검증한다."""

from datetime import timedelta
from uuid import uuid4

import pytest

from app.modules.classification.service import initialize_policy
from app.platform.database.store import UnitOfWork
from app.workers.engine import execute
from tests.test_company_workflows import _start_company_run

pytest_plugins = ["tests.test_company_workflows"]


def _seed_company_report(company_case):
    request, ids, runtime = company_case
    company, template, work = _start_company_run(request, ids, runtime)
    report_body = {
        "sections": [{"id": "summary", "text": "초안 본문"}],
        "followups": [],
    }
    delivery_config = {
        "recipients": [],
        "attachment_ref_ids": [],
        "output_format": "pdf",
        "output_source_ids": [],
    }

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        run = u.get("workflow_runs", work["run"]["id"])
        report = u.add(
            "reports",
            workflow_id=work["workflow"]["id"],
            owner_company_id=company["id"],
            work_context=run["work_context"],
            latest_revision_id=None,
            known_max_version=1,
            state_version=1,
        )
        revision = u.add(
            "report_revisions",
            owner_id=None,
            owner_company_id=company["id"],
            workflow_id=work["workflow"]["id"],
            report_id=report["id"],
            run_id=run["id"],
            version_no=1,
            template_id=template["id"],
            title="회사 보고서",
            body=report_body,
            source_refs=[],
            delivery_config=delivery_config,
            created_by=ids["bob"],
            completion_policy="independent_review",
        )
        u.change("reports", {"id": report["id"]}, latest_revision_id=revision["id"])
        edit = u.add(
            "edit_sessions",
            report_id=report["id"],
            run_id=run["id"],
            base_revision_id=revision["id"],
            observed_review_id=None,
            user_id=ids["bob"],
            status="editing",
            draft_body={
                "title": revision["title"],
                "body": report_body,
                "delivery_config": delivery_config,
            },
            draft_version=1,
            dirty=True,
            last_heartbeat_at=u.timestamp,
            first_saved_at=u.timestamp,
            last_saved_at=u.timestamp,
            expires_at=u.timestamp + timedelta(days=1),
            approval_conflict_id=None,
            assignment_epoch=run["assignment_epoch"],
            authz_revision=u.get("companies", company["id"])["authz_revision"],
        )
        initialize_policy(u, "report", report["id"], "L1", ids["bob"])

    return request, ids, runtime, company, report, revision, edit


def _recheck(
    request, actor, report, revision, edit, *, revision_id=None, draft_version=1
):
    return request(
        actor,
        "POST",
        f"/reports/{report['id']}/rechecks",
        json={
            "revision_id": revision_id or revision["id"],
            "section_ids": ["summary"],
            "edit_session_id": edit["id"],
            "expected_draft_version": draft_version,
        },
    )


def _check_jobs(runtime, revision_id):
    with runtime.engine.begin() as connection:
        return UnitOfWork(connection).rows(
            "jobs", target_id=revision_id, kind="check_report", live=False
        )


def test_배정된_회사담당자는_수정본을_재검수하고_결과를_기록한다(company_case):
    request, _, runtime, _, report, revision, edit = _seed_company_report(company_case)

    response = _recheck(request, "bob", report, revision, edit)

    assert response.status_code == 202, response.text
    job_id = response.json()["data"]["job_id"]
    if not execute(runtime, job_id):
        with runtime.engine.begin() as connection:
            failure = UnitOfWork(connection).get("jobs", job_id)["error_info"]
        pytest.fail(f"company recheck worker failed: {failure}")
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        checks = u.rows(
            "report_checks",
            revision_id=revision["id"],
            edit_session_id=edit["id"],
            draft_version=1,
        )
        assert len(checks) == 1
        assert checks[0]["kind"] == "recheck"
        assert u.get("jobs", job_id)["status"] == "succeeded"


def test_비담당_회사구성원은_재검수_작업을_등록하지_못한다(company_case):
    request, _, runtime, _, report, revision, edit = _seed_company_report(company_case)
    before = len(_check_jobs(runtime, revision["id"]))

    response = _recheck(request, "charlie", report, revision, edit)

    assert response.status_code == 404, response.text
    assert len(_check_jobs(runtime, revision["id"])) == before


@pytest.mark.parametrize(
    ("revision_id", "draft_version", "expected_code"),
    [
        (str(uuid4()), 1, "REVISION_CONFLICT"),
        (None, 0, "DRAFT_VERSION_CONFLICT"),
    ],
    ids=["구버전", "구초안"],
)
def test_재검수_요청의_버전이_오래되면_작업을_등록하지_않는다(
    company_case, revision_id, draft_version, expected_code
):
    request, _, runtime, _, report, revision, edit = _seed_company_report(company_case)

    response = _recheck(
        request,
        "bob",
        report,
        revision,
        edit,
        revision_id=revision_id,
        draft_version=draft_version,
    )

    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == expected_code
    assert _check_jobs(runtime, revision["id"]) == []


def test_초안이_바뀐_뒤_도착한_재검수_결과를_저장하지_않는다(company_case):
    request, _, runtime, _, report, revision, edit = _seed_company_report(company_case)
    response = _recheck(request, "bob", report, revision, edit)
    assert response.status_code == 202, response.text
    job_id = response.json()["data"]["job_id"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        draft = u.get("edit_sessions", edit["id"])["draft_body"]
        draft["body"]["sections"][0]["text"] = "재검수 이후 변경된 초안"
        u.change(
            "edit_sessions",
            {"id": edit["id"]},
            draft_body=draft,
            draft_version=2,
        )

    assert not execute(runtime, job_id)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        job = u.get("jobs", job_id)
        attempt = u.one("job_attempts", job_id=job_id)
        assert job["status"] == "failed"
        assert job["error_code"] == "DRAFT_VERSION_CONFLICT"
        assert attempt["effect_started_at"] is None
        assert (
            u.rows(
                "report_checks",
                revision_id=revision["id"],
                edit_session_id=edit["id"],
                live=False,
            )
            == []
        )
