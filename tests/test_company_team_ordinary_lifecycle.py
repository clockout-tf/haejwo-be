"""회사 소속 팀원의 일반 양식 보고서 생명주기를 검증한다."""

import json
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

from app.core.config import CompanyAIBudget
from app.modules.report import AIResponse
from app.platform.database.store import UnitOfWork
from app.platform.openai_report import OpenAIReportAdapter
from app.workers.engine import execute
from tests.test_company_workflows import (
    _create,
    _set_company_member,
    _set_company_team_member,
)

pytest_plugins = ["tests.test_company_workflows"]


class StubNativeReportAdapter(OpenAIReportAdapter):
    """Run the real adapter contract without making network requests."""

    def __init__(self, config):
        super().__init__(config)
        self.call_roles: list[str] = []

    def _call(
        self,
        model,
        payload,
        schema,
        instruction,
        *,
        budget_role="generation",
        on_request_started=None,
    ):
        self.call_roles.append(budget_role)
        if on_request_started is not None:
            on_request_started()
        if budget_role == "review":
            value = {"findings": []}
        else:
            from tests.fixtures.adapters import _native_draft

            value = _native_draft(payload["sources"], payload["template"])
        return AIResponse(value, 100, 20, f"stub-{len(self.call_roles)}")


def _create_company_team_member(request, ids, runtime):
    company = _create(request, ids["alice"], f"일반 양식 팀 흐름 {uuid4()}")
    _set_company_member(request, runtime, company["id"], ids["bob"], True)
    with runtime.engine.begin() as connection:
        current = UnitOfWork(connection).get("companies", company["id"])
    created = request(
        "alice",
        "POST",
        f"/admin/companies/{company['id']}/teams",
        json={
            "expected_company_revision": current["revision"],
            "initial_admin_id": ids["alice"],
            "name": f"일반 양식 팀 {uuid4()}",
        },
    )
    assert created.status_code == 201, created.text
    team_id = created.json()["data"]["id"]
    _set_company_team_member(request, runtime, company["id"], team_id, ids["bob"], True)
    return company, team_id


def _register_public_ordinary_template(runtime):
    from app.modules.settings.templates import register_template

    template_root = Path(__file__).parents[1] / "docs" / "approved_report_templates"
    definition = json.loads(
        (template_root / "definitions" / "weekly_report.json").read_bytes()
    )
    with runtime.engine.begin() as connection:
        return register_template(
            UnitOfWork(connection),
            definition["template_key"],
            definition["version"],
            definition["schema"],
            markdown_data=(template_root / "01_weekly_report.md").read_bytes(),
            docx_data=(template_root / "01_weekly_report.docx").read_bytes(),
            storage=runtime.storage,
        )


def _start_team_report(request, company, team_id, template_id):
    started = request(
        "bob",
        "POST",
        "/workflows",
        json={
            "work_context": {"kind": "team", "org_id": team_id},
            "completion_policy": "independent_review",
            "template_id": template_id,
            "input_modes": ["direct"],
            "source_ids": [],
            "period_start": "2025-02-01T00:00:00+09:00",
            "period_end": "2025-03-01T00:00:00+09:00",
        },
    )
    assert started.status_code == 201, started.text
    run_id = started.json()["data"]["run"]["id"]

    content = b"Synthetic weekly update: two tasks completed and one remains planned."
    filename = "weekly-update.txt"
    selected = request(
        "bob",
        "POST",
        f"/runs/{run_id}/inputs",
        json={"source_kind": "direct", "client_filename": filename},
    )
    assert selected.status_code == 201, selected.text
    input_id = selected.json()["data"]["id"]
    uploaded = request(
        "bob",
        "POST",
        "/uploads",
        json={
            "purpose": "input",
            "run_id": run_id,
            "input_id": input_id,
            "filename": filename,
            "media_type": "text/plain",
            "size_bytes": len(content),
            "owner": {"kind": "company", "company_id": company["id"]},
        },
    )
    assert uploaded.status_code == 201, uploaded.text
    upload_id = uploaded.json()["data"]["id"]
    staged = request("bob", "PUT", f"/uploads/{upload_id}/content", content=content)
    assert staged.status_code == 200, staged.text
    attached = request(
        "bob",
        "POST",
        f"/inputs/{input_id}/upload",
        json={"upload_id": upload_id, "initial_classification": "L1"},
    )
    assert attached.status_code == 202, attached.text
    complete = request(
        "bob",
        "POST",
        f"/runs/{run_id}/input-selection/complete",
        json={"input_modes": ["direct"]},
    )
    assert complete.status_code == 200, complete.text
    return run_id


def _configure_fake_provider(runtime, company_id):
    runtime.config = runtime.config.model_copy(
        update={
            "use_test_adapters": False,
            "ai_adapter": "openai",
            "openai_api_key": "stub-only-no-network",
            "ai_company_budgets": {
                company_id: CompanyAIBudget(
                    daily_limit_microusd=1_000_000,
                    monthly_limit_microusd=10_000_000,
                )
            },
            "ai_daily_cost_limit_microusd": 1_000_000,
            "ai_monthly_cost_limit_microusd": 10_000_000,
            "ai_context_limit": 100_000,
            "review_ai_context_limit": 100_000,
            "ai_input_price_microusd_per_million": 1_000,
            "ai_output_price_microusd_per_million": 1_000,
            "review_ai_input_price_microusd_per_million": 1_000,
            "review_ai_output_price_microusd_per_million": 1_000,
        }
    )
    adapter = StubNativeReportAdapter(runtime.config)
    runtime.adapters.llm = adapter
    return adapter


def _finish_lifecycle(request, runtime, run_id, adapter):
    with runtime.engine.begin() as connection:
        extraction = UnitOfWork(connection).one(
            "jobs", run_id=run_id, kind="extract_document"
        )
    assert extraction and execute(runtime, extraction["id"])
    with runtime.engine.begin() as connection:
        generation = UnitOfWork(connection).one(
            "jobs", run_id=run_id, kind="generate_report"
        )
    assert generation
    generated = execute(runtime, generation["id"])
    if not generated:
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            failed_job = u.get("jobs", generation["id"])
            failed_run = u.get("workflow_runs", run_id)
        assert generated, (
            f"generation failed with code={failed_job['error_code']} "
            f"status={failed_job['status']} provider_roles={adapter.call_roles} "
            f"run_status={failed_run['status']} "
            f"snapshot_present={failed_run['generation_input_snapshot'] is not None}"
        )

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        revision = u.one("report_revisions", run_id=run_id)
        generated_section = next(
            section
            for section in revision["body"]["sections"]
            if section["id"] == "current_week_tasks"
        )
        assert generated_section["text"].strip()
        initial_check = u.one(
            "jobs", run_id=run_id, target_id=revision["id"], kind="check_report"
        )
    assert initial_check and execute(runtime, initial_check["id"])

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
    edited_section = next(
        section
        for section in draft["body"]["sections"]
        if section["id"] == "current_week_tasks"
    )
    edited_section["text"] = "팀원이 직접 수정한 합성 보고서 문장입니다."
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
    recheck = request(
        "bob",
        "POST",
        f"/reports/{revision['report_id']}/rechecks",
        json={
            "revision_id": revision["id"],
            "section_ids": ["current_week_tasks"],
            "edit_session_id": edit_id,
            "expected_draft_version": saved.json()["data"]["draft_version"],
        },
    )
    assert recheck.status_code == 202, recheck.text
    assert execute(runtime, recheck.json()["data"]["job_id"])
    committed = request(
        "bob",
        "POST",
        f"/edits/{edit_id}/commit",
        json={
            "expected_revision_id": revision["id"],
            "expected_draft_version": saved.json()["data"]["draft_version"],
        },
    )
    assert committed.status_code == 201, committed.text
    loaded = request("bob", "GET", f"/reports/{revision['report_id']}")
    assert loaded.status_code == 200, loaded.text
    current_revision = loaded.json()["data"]["current_revision"]
    saved_section = next(
        section
        for section in current_revision["body"]["sections"]
        if section["id"] == "current_week_tasks"
    )
    assert saved_section["text"] == ("팀원이 직접 수정한 합성 보고서 문장입니다.")
    assert adapter.call_roles == ["generation", "review", "review"]
    return revision


def test_회사팀_일반구성원의_일반양식_보고서가_회사원장에만_정산된다(company_case):
    request, ids, runtime = company_case
    company, team_id = _create_company_team_member(request, ids, runtime)
    template = _register_public_ordinary_template(runtime)
    run_id = _start_team_report(request, company, team_id, template["id"])
    adapter = _configure_fake_provider(runtime, company["id"])
    _finish_lifecycle(request, runtime, run_id, adapter)

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        run = u.get("workflow_runs", run_id)
        jobs = u.rows("jobs", run_id=run_id)
        attempts = [
            attempt
            for attempt in u.rows("job_attempts", access_state="active")
            if attempt["job_id"] in {job["id"] for job in jobs}
        ]
        settled = [
            attempt for attempt in attempts if attempt["usage_state"] == "confirmed"
        ]
        assert run["work_context"] == {"kind": "team", "org_id": team_id}
        assert run["owner_id"] is None
        assert run["owner_company_id"] == company["id"]
        assert len(settled) == 3
        assert all(attempt["usage_company_id"] == company["id"] for attempt in settled)
        assert all(attempt["usage_user_id"] is None for attempt in settled)
        assert all(attempt["usage_actor_user_id"] == ids["bob"] for attempt in settled)
        assert all(attempt["actual_cost_microusd"] == 1 for attempt in settled)
        period_start = min(attempt["started_at"] for attempt in settled) - timedelta(
            seconds=1
        )
        period_end = u.timestamp

    query = {
        "period_start": period_start.isoformat(),
        "period_end": period_end.isoformat(),
    }
    personal = request(
        "operator", "GET", f"/ops/users/{ids['bob']}/ai-usage", params=query
    )
    assert personal.status_code == 200, personal.text
    assert personal.json()["data"]["ai"]["confirmed_cost_microusd"] == 0
    company_usage = request(
        "operator",
        "GET",
        f"/ops/companies/{company['id']}/usage",
        params={"start_at": period_start.isoformat(), "end_at": period_end.isoformat()},
    )
    assert company_usage.status_code == 200, company_usage.text
    assert company_usage.json()["data"]["ai"]["confirmed_cost_microusd"] == 3
