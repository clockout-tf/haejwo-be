"""Company-team and personal calculation attempts use distinct ledgers."""

import json
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from app.core.config import CompanyAIBudget
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import sha
from app.workers.engine import execute
from tests.test_company_calculation_lifecycle_stub import StubbedReportAdapter
from tests.test_company_calculation_templates import _register_template
from tests.test_company_workflows import (
    _create,
    _set_company_member,
    _set_company_team_member,
)

pytest_plugins = ["tests.test_company_workflows"]


def _register_public_template(u, runtime, actor_id):
    registered = _register_template(u, None, "declarative", runtime, actor_id)
    template = registered["template"]
    source = b"synthetic public template source for ledger reconciliation"
    object_key = f"system/templates/{template['template_key']}/v1/source.pdf"
    runtime.storage.put(object_key, source)
    u.add(
        "report_template_assets",
        template_id=template["id"],
        asset_role="source",
        object_key=object_key,
        file_ref_id=None,
        filename="source.pdf",
        media_type="application/pdf",
        sha256=sha(source),
        size_bytes=len(source),
        asset_key="source",
    )
    schema_path = (
        Path(__file__).parents[1] / "tests/fixtures/reports/personal_fixture.json"
    )
    schema = json.loads(schema_path.read_text())
    schema["template_key"] = template["template_key"]
    schema["owner"] = {"kind": "public"}
    u.change("report_templates", {"id": template["id"]}, schema=schema)
    return template, registered["scope"]


def _prepare_run(request, actor, company_id, template_id, scope, context_kind, org_id):
    work_context = (
        {"kind": "team", "org_id": org_id}
        if context_kind == "team"
        else (
            {"kind": "company", "company_id": company_id, "org_id": None}
            if context_kind == "company"
            else {"kind": "personal"}
        )
    )
    started = request(
        actor,
        "POST",
        "/workflows",
        json={
            "work_context": work_context,
            "completion_policy": (
                "independent_review"
                if context_kind in {"team", "company"}
                else "private_finalize"
            ),
            "template_id": template_id,
            "input_modes": ["direct"],
            "source_ids": [],
            "scope_values": scope,
            "period_start": "2025-02-01T00:00:00+09:00",
            "period_end": "2025-03-01T00:00:00+09:00",
        },
    )
    assert started.status_code == 201, started.text
    run_id = started.json()["data"]["run"]["id"]
    filename = "tasks.csv"
    data = (
        "task_id,date,state\n"
        "t1,2025-02-03T09:00:00+09:00,planned\n"
        "t2,2025-02-04T09:00:00+09:00,completed\n"
    ).encode()
    selected = request(
        actor,
        "POST",
        f"/runs/{run_id}/inputs",
        json={"source_kind": "direct", "client_filename": filename, "role_id": "tasks"},
    )
    assert selected.status_code == 201, selected.text
    input_id = selected.json()["data"]["id"]
    owner = (
        {"kind": "company", "company_id": company_id}
        if context_kind in {"team", "company"}
        else None
    )
    upload_body = {
        "purpose": "input",
        "run_id": run_id,
        "input_id": input_id,
        "filename": filename,
        "media_type": "text/csv",
        "size_bytes": len(data),
    }
    if owner:
        upload_body["owner"] = owner
    upload = request(actor, "POST", "/uploads", json=upload_body)
    assert upload.status_code == 201, upload.text
    upload_id = upload.json()["data"]["id"]
    staged = request(actor, "PUT", f"/uploads/{upload_id}/content", content=data)
    assert staged.status_code == 200, staged.text
    attached = request(
        actor,
        "POST",
        f"/inputs/{input_id}/upload",
        json={"upload_id": upload_id, "initial_classification": "L1"},
    )
    assert attached.status_code == 202, attached.text
    completed = request(
        actor,
        "POST",
        f"/runs/{run_id}/input-selection/complete",
        json={"input_modes": ["direct"]},
    )
    assert completed.status_code == 200, completed.text
    return run_id


def _set_stub_provider(runtime, company_id):
    runtime.config = runtime.config.model_copy(
        update={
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
    adapter = StubbedReportAdapter()
    adapter.field_id = "analysis"
    from app.platform.openai_report import OpenAIReportAdapter

    runtime.adapters.llm = OpenAIReportAdapter(runtime.config)
    runtime.adapters.llm._call = adapter._call
    return adapter


def _complete_report_lifecycle(request, runtime, actor, run_id, adapter):
    with runtime.engine.begin() as connection:
        extraction = UnitOfWork(connection).one(
            "jobs", run_id=run_id, kind="extract_document"
        )
    assert extraction
    if not execute(runtime, extraction["id"]):
        with runtime.engine.begin() as connection:
            error = UnitOfWork(connection).get("jobs", extraction["id"])["error_info"]
        pytest.fail(f"document extraction failed before report generation: {error}")
    with runtime.engine.begin() as connection:
        generation = UnitOfWork(connection).one(
            "jobs", run_id=run_id, kind="generate_report"
        )
    assert generation and execute(runtime, generation["id"])
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        revision = u.one("report_revisions", run_id=run_id)
        facts = revision["body"]["data"]["facts"]
        assert facts["planned_count"]["value"] == 2
        assert facts["completed_count"]["value"] == 1
        assert facts["completion_rate"]["value"] == "50"
        check_job = u.one(
            "jobs", run_id=run_id, target_id=revision["id"], kind="check_report"
        )
    assert check_job and execute(runtime, check_job["id"])

    edit = request(
        actor,
        "POST",
        f"/reports/{revision['report_id']}/edits",
        json={
            "expected_revision_id": revision["id"],
            "observed_review_id": None,
            "observed_approval_id": None,
        },
    )
    assert edit.status_code == 201, edit.text
    edit_id = edit.json()["data"]["id"]
    draft = edit.json()["data"]["draft"]
    draft["body"]["authored"]["analysis"] = "회사 팀과 개인 경계 확인"
    saved = request(
        actor,
        "PUT",
        f"/edits/{edit_id}/draft",
        json={
            "expected_revision_id": revision["id"],
            "expected_draft_version": edit.json()["data"]["draft_version"],
            "draft": draft,
        },
    )
    assert saved.status_code == 200, saved.text
    recheck = request(
        actor,
        "POST",
        f"/reports/{revision['report_id']}/rechecks",
        json={
            "revision_id": revision["id"],
            "section_ids": ["analysis"],
            "edit_session_id": edit_id,
            "expected_draft_version": saved.json()["data"]["draft_version"],
        },
    )
    assert recheck.status_code == 202, recheck.text
    assert execute(runtime, recheck.json()["data"]["job_id"])
    committed = request(
        actor,
        "POST",
        f"/edits/{edit_id}/commit",
        json={
            "expected_revision_id": revision["id"],
            "expected_draft_version": saved.json()["data"]["draft_version"],
        },
    )
    assert committed.status_code == 201, committed.text
    loaded = request(actor, "GET", f"/reports/{revision['report_id']}")
    assert loaded.status_code == 200, loaded.text
    final_revision = loaded.json()["data"]["current_revision"]
    assert final_revision["body"]["data"]["authored"]["analysis"] == (
        "회사 팀과 개인 경계 확인"
    )
    assert final_revision["body"]["data"]["facts"] == facts
    assert adapter.call_roles == ["generation", "review", "review"]
    return revision


@pytest.mark.parametrize("context_kind", ["team", "personal"])
def test_회사구성원의_팀과_개인_계산사용량은_소유자별로_분리된다(
    company_case, context_kind: str
):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"팀 개인 ledger {uuid4()}")
    _set_company_member(request, runtime, company["id"], ids["bob"], True)
    org_id = None
    if context_kind == "team":
        with runtime.engine.begin() as connection:
            current = UnitOfWork(connection).get("companies", company["id"])
        created_team = request(
            "alice",
            "POST",
            f"/admin/companies/{company['id']}/teams",
            json={
                "expected_company_revision": current["revision"],
                "initial_admin_id": ids["alice"],
                "name": f"계산 팀 {uuid4()}",
            },
        )
        assert created_team.status_code == 201, created_team.text
        org_id = created_team.json()["data"]["id"]
        _set_company_team_member(
            request, runtime, company["id"], org_id, ids["bob"], True
        )

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        template, scope = _register_public_template(u, runtime, ids["bob"])
    run_id = _prepare_run(
        request,
        "bob",
        company["id"],
        template["id"],
        scope,
        context_kind,
        org_id,
    )
    if context_kind == "team":
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            run = u.get("workflow_runs", run_id)
            work = u.get("workflows", run["workflow_id"])
            membership = u.one(
                "org_memberships", org_id=org_id, user_id=ids["bob"], active=True
            )
            item = u.one("input_items", run_id=run_id)
            upload = u.get("upload_reservations", item["upload_id"])
        assert run["owner_company_id"] == company["id"]
        assert work["owner_company_id"] == company["id"]
        assert run["work_context"] == {"kind": "team", "org_id": org_id}
        assert work["work_context"] == run["work_context"]
        assert membership is not None
        assert upload["owner_company_id"] == company["id"]
    adapter = _set_stub_provider(runtime, company["id"])
    revision = _complete_report_lifecycle(request, runtime, "bob", run_id, adapter)

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        run_jobs = u.rows("jobs", run_id=run_id)
        run_job_ids = {row["id"] for row in run_jobs}
        attempts = [
            row
            for row in u.rows("job_attempts", access_state="active")
            if row["job_id"] in run_job_ids
        ]
        confirmed_attempts = [
            row for row in attempts if row["usage_state"] == "confirmed"
        ]
        if context_kind == "team":
            selected = [
                row
                for row in confirmed_attempts
                if row["usage_company_id"] == company["id"]
                and row["usage_actor_user_id"] == ids["bob"]
            ]
            assert len(selected) == 3, [
                {
                    "usage_state": row["usage_state"],
                    "usage_company_id": row["usage_company_id"],
                    "usage_user_id": row["usage_user_id"],
                    "usage_actor_user_id": row["usage_actor_user_id"],
                }
                for row in attempts
            ]
            assert all(row["usage_user_id"] is None for row in selected)
        else:
            selected = [
                row for row in confirmed_attempts if row["usage_user_id"] == ids["bob"]
            ]
            assert len(selected) == 3, [
                {
                    "usage_state": row["usage_state"],
                    "usage_company_id": row["usage_company_id"],
                    "usage_user_id": row["usage_user_id"],
                    "usage_actor_user_id": row["usage_actor_user_id"],
                }
                for row in attempts
            ]
            assert all(row["usage_company_id"] is None for row in selected)
        start = min(row["started_at"] for row in selected) - timedelta(seconds=1)
        end = u.timestamp

    params = {"period_start": start.isoformat(), "period_end": end.isoformat()}
    personal_usage = request(
        "operator", "GET", f"/ops/users/{ids['bob']}/ai-usage", params=params
    )
    assert personal_usage.status_code == 200, personal_usage.text
    personal_ai = personal_usage.json()["data"]["ai"]
    company_usage = request(
        "operator",
        "GET",
        f"/ops/companies/{company['id']}/usage",
        params={"start_at": start.isoformat(), "end_at": end.isoformat()},
    )
    assert company_usage.status_code == 200, company_usage.text
    company_ai = company_usage.json()["data"]["ai"]
    if context_kind == "team":
        assert personal_ai["confirmed_cost_microusd"] == 0
        assert company_ai["confirmed_cost_microusd"] == sum(
            row["actual_cost_microusd"] for row in selected
        )
        assert company_ai["confirmed_cost_microusd"] == 3
    else:
        assert personal_ai["confirmed_cost_microusd"] == sum(
            row["actual_cost_microusd"] for row in selected
        )
        assert personal_ai["confirmed_cost_microusd"] == 3
        assert company_ai["confirmed_cost_microusd"] == 0
    assert revision["report_id"]
