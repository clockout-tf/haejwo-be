"""생성 후 회사 권한이 회수되면 검수 AI가 호출되지 않는지 검증한다."""

import json
from pathlib import Path
from uuid import uuid4

from app.modules.settings.service import initialize
from app.modules.settings.templates import register_template
from app.platform.database.store import UnitOfWork
from app.workers.engine import execute
from tests.test_company_purge import _import
from tests.test_company_workflows import _create, _set_company_member

pytest_plugins = ["tests.test_company_workflows"]

NATIVE_TEMPLATES = Path(__file__).parents[1] / "docs" / "approved_report_templates"


def _prepare_company_library_run(company_case):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"검수 권한 회수 {uuid4()}")
    _set_company_member(request, runtime, company["id"], ids["bob"], True)
    source = "외부 근거 없이 검수 차단을 확인하는 합성 회사 자료입니다.".encode()
    company_document = _import(request, company["id"], source, revision=2)
    definition = json.loads(
        (NATIVE_TEMPLATES / "definitions" / "weekly_report.json").read_bytes()
    )

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change(
            "classification_policies",
            {
                "resource_type": "document",
                "resource_id": company_document["document_id"],
            },
            classification="L1",
            confirmation_state="confirmed",
        )
        for actor in ("alice", "bob"):
            initialize(u, ids[actor])
        template = register_template(
            u,
            definition["template_key"],
            definition["version"],
            definition["schema"],
            markdown_data=(NATIVE_TEMPLATES / "01_weekly_report.md").read_bytes(),
            docx_data=(NATIVE_TEMPLATES / "01_weekly_report.docx").read_bytes(),
            storage=runtime.storage,
        )
        file_ref_id = u.get("document_versions", company_document["version_id"])[
            "file_ref_id"
        ]

    started = request(
        "bob",
        "POST",
        "/workflows",
        json={
            "work_context": {
                "kind": "company",
                "company_id": company["id"],
                "org_id": None,
            },
            "template_id": template["id"],
            "input_modes": ["direct"],
            "source_ids": [],
        },
    )
    assert started.status_code == 201, started.text
    run_id = started.json()["data"]["run"]["id"]

    with runtime.engine.begin() as connection:
        company_row = UnitOfWork(connection).get("companies", company["id"])
    granted = request(
        "alice",
        "PUT",
        f"/admin/companies/{company['id']}/grants",
        json={
            "expected_company_revision": company_row["revision"],
            "resource_kind": "document",
            "resource_id": company_document["document_id"],
            "user_id": ids["bob"],
            "role": "reader",
            "active": True,
        },
    )
    assert granted.status_code == 200, granted.text
    selected = request(
        "bob",
        "POST",
        f"/runs/{run_id}/inputs",
        json={
            "source_kind": "company_library",
            "company_document_version_id": company_document["version_id"],
        },
    )
    assert selected.status_code == 201, selected.text
    completed = request(
        "bob",
        "POST",
        f"/runs/{run_id}/input-selection/complete",
        json={"input_modes": ["direct"]},
    )
    assert completed.status_code == 200, completed.text
    assert runtime.config.use_test_adapters
    assert runtime.adapters.llm is None

    calls = []
    original_generate = runtime.adapters.generate
    original_check = runtime.adapters.check

    def record_generation(*args, **kwargs):
        calls.append("generation")
        return original_generate(*args, **kwargs)

    def record_check(*args, **kwargs):
        calls.append("review")
        return original_check(*args, **kwargs)

    runtime.adapters.generate = record_generation
    runtime.adapters.check = record_check
    return request, ids, runtime, company, company_document, file_ref_id, run_id, calls


def _execute_generation_and_get_revision(runtime, run_id):
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        generation = u.one("jobs", run_id=run_id, kind="generate_report")
    assert generation is not None
    assert execute(runtime, generation["id"])
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        revision = u.one("report_revisions", run_id=run_id)
        check = u.one(
            "jobs",
            run_id=run_id,
            target_id=revision["id"],
            kind="check_report",
        )
    assert revision is not None
    assert check is not None
    return revision, check


def _billable_usage(u, run_id):
    job_ids = {job["id"] for job in u.rows("jobs", run_id=run_id)}
    return tuple(
        sorted(
            (
                row["usage_state"],
                row["reserved_cost_microusd"],
                row["actual_cost_microusd"],
            )
            for row in u.rows("job_attempts", access_state="active")
            if row["job_id"] in job_ids
            and row["usage_state"] in {"reserved", "confirmed", "unknown"}
        )
    )


def _assert_denied_without_usage(runtime, run_id, job_id, calls, expected_calls):
    assert calls == expected_calls
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        job = u.get("jobs", job_id)
        attempt = u.one("job_attempts", job_id=job_id)
        assert job["status"] == "cancelled"
        if attempt is not None:
            assert attempt["usage_state"] not in {"reserved", "confirmed", "unknown"}
            assert attempt["reserved_cost_microusd"] in (None, 0)
            assert attempt["actual_cost_microusd"] in (None, 0)


def test_생성후_회사구성원권한이_회수되면_초기검수는_호출과비용없이_차단된다(
    company_case,
):
    request, ids, runtime, company, _, _, run_id, calls = _prepare_company_library_run(
        company_case
    )
    revision, initial_check = _execute_generation_and_get_revision(runtime, run_id)
    assert calls == ["generation"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        usage_before = _billable_usage(u, run_id)

    _set_company_member(request, runtime, company["id"], ids["bob"], False)

    assert execute(runtime, initial_check["id"]) is False
    _assert_denied_without_usage(
        runtime, run_id, initial_check["id"], calls, ["generation"]
    )
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert _billable_usage(u, run_id) == usage_before
        assert u.rows("report_checks", revision_id=revision["id"], live=False) == []


def test_초기검수후_원본권한이_회수되면_재검수는_호출과비용없이_차단된다(
    company_case,
):
    request, ids, runtime, company, company_document, _, run_id, calls = (
        _prepare_company_library_run(company_case)
    )
    revision, initial_check = _execute_generation_and_get_revision(runtime, run_id)
    assert execute(runtime, initial_check["id"])
    assert calls == ["generation", "review"]

    created = request(
        "bob",
        "POST",
        f"/reports/{revision['report_id']}/edits",
        json={
            "expected_revision_id": revision["id"],
            "observed_review_id": None,
            "observed_approval_id": None,
        },
    )
    assert created.status_code == 201, created.text
    edit_id = created.json()["data"]["id"]
    draft = created.json()["data"]["draft"]
    section_id = draft["body"]["sections"][0]["id"]
    draft["body"]["sections"][0]["text"] = "합성 편집 내용"
    saved = request(
        "bob",
        "PUT",
        f"/edits/{edit_id}/draft",
        json={
            "expected_revision_id": revision["id"],
            "expected_draft_version": created.json()["data"]["draft_version"],
            "draft": draft,
        },
    )
    assert saved.status_code == 200, saved.text
    queued = request(
        "bob",
        "POST",
        f"/reports/{revision['report_id']}/rechecks",
        json={
            "revision_id": revision["id"],
            "section_ids": [section_id],
            "edit_session_id": edit_id,
            "expected_draft_version": saved.json()["data"]["draft_version"],
        },
    )
    assert queued.status_code == 202, queued.text
    recheck_id = queued.json()["data"]["job_id"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        usage_before = _billable_usage(u, run_id)
        company_row = u.get("companies", company["id"])

    revoked = request(
        "alice",
        "PUT",
        f"/admin/companies/{company['id']}/grants",
        json={
            "expected_company_revision": company_row["revision"],
            "resource_kind": "document",
            "resource_id": company_document["document_id"],
            "user_id": ids["bob"],
            "role": "reader",
            "active": False,
        },
    )
    assert revoked.status_code == 200, revoked.text

    assert execute(runtime, recheck_id) is False
    _assert_denied_without_usage(
        runtime, run_id, recheck_id, calls, ["generation", "review"]
    )
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert _billable_usage(u, run_id) == usage_before
        assert (
            u.rows(
                "report_checks",
                revision_id=revision["id"],
                edit_session_id=edit_id,
                live=False,
            )
            == []
        )
