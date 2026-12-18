"""Fake-provider calculation attempts reconcile with company usage totals."""

import json
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

from app.core.config import CompanyAIBudget
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import sha
from app.workers.engine import execute
from tests.test_company_calculation_lifecycle_stub import StubbedReportAdapter
from tests.test_company_calculation_templates import _register_template
from tests.test_company_workflows import _create, _set_company_member

pytest_plugins = ["tests.test_company_workflows"]


def test_회사_계산_생성검수재검수_정산액이_운영사용량과_일치한다(company_case):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"사용량 대조 {uuid4()}")
    _set_company_member(request, runtime, company["id"], ids["bob"], True)

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        registered = _register_template(u, None, "declarative", runtime, ids["bob"])
        template = registered["template"]
        template_source = b"synthetic public calculation template source"
        object_key = f"system/templates/{template['template_key']}/v1/source.pdf"
        runtime.storage.put(object_key, template_source)
        u.add(
            "report_template_assets",
            template_id=template["id"],
            asset_role="source",
            object_key=object_key,
            file_ref_id=None,
            filename="source.pdf",
            media_type="application/pdf",
            sha256=sha(template_source),
            size_bytes=len(template_source),
            asset_key="source",
        )
        definition_path = (
            Path(__file__).parents[1] / "tests/fixtures/reports/personal_fixture.json"
        )
        definition = json.loads(definition_path.read_text())
        definition["template_key"] = template["template_key"]
        definition["owner"] = {"kind": "public"}
        u.change("report_templates", {"id": template["id"]}, schema=definition)
        scope_values = registered["scope"]

    filename = "tasks.csv"
    media_type = "text/csv"
    input_bytes = (
        "task_id,date,state\n"
        "t1,2025-02-03T09:00:00+09:00,planned\n"
        "t2,2025-02-04T09:00:00+09:00,completed\n"
    ).encode()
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
            "completion_policy": "independent_review",
            "template_id": template["id"],
            "input_modes": ["direct"],
            "source_ids": [],
            "scope_values": scope_values,
            "period_start": "2025-02-01T00:00:00+09:00",
            "period_end": "2025-03-01T00:00:00+09:00",
        },
    )
    assert started.status_code == 201, started.text
    run_id = started.json()["data"]["run"]["id"]

    selected = request(
        "bob",
        "POST",
        f"/runs/{run_id}/inputs",
        json={
            "source_kind": "direct",
            "client_filename": filename,
            "role_id": "tasks",
        },
    )
    assert selected.status_code == 201, selected.text
    input_id = selected.json()["data"]["id"]
    upload = request(
        "bob",
        "POST",
        "/uploads",
        json={
            "purpose": "input",
            "run_id": run_id,
            "input_id": input_id,
            "filename": filename,
            "media_type": media_type,
            "size_bytes": len(input_bytes),
            "owner": {"kind": "company", "company_id": company["id"]},
        },
    )
    assert upload.status_code == 201, upload.text
    upload_id = upload.json()["data"]["id"]
    staged = request("bob", "PUT", f"/uploads/{upload_id}/content", content=input_bytes)
    assert staged.status_code == 200, staged.text
    attached = request(
        "bob",
        "POST",
        f"/inputs/{input_id}/upload",
        json={"upload_id": upload_id, "initial_classification": "L1"},
    )
    assert attached.status_code == 202, attached.text
    completed = request(
        "bob",
        "POST",
        f"/runs/{run_id}/input-selection/complete",
        json={"input_modes": ["direct"]},
    )
    assert completed.status_code == 200, completed.text

    runtime.config = runtime.config.model_copy(
        update={
            "ai_adapter": "openai",
            "openai_api_key": "stub-only-no-network",
            "ai_company_budgets": {
                company["id"]: CompanyAIBudget(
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

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        extraction = u.one("jobs", run_id=run_id, kind="extract_document")
    assert extraction and execute(runtime, extraction["id"])
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        generation = u.one("jobs", run_id=run_id, kind="generate_report")
    assert generation and execute(runtime, generation["id"])

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        revision = u.one("report_revisions", run_id=run_id)
        original_facts = revision["body"]["data"]["facts"]
        assert original_facts["planned_count"]["value"] == 2
        assert original_facts["completed_count"]["value"] == 1
        assert original_facts["completion_rate"]["value"] == "50"
        initial_check = u.one(
            "jobs", run_id=run_id, target_id=revision["id"], kind="check_report"
        )
    assert initial_check and execute(runtime, initial_check["id"])

    created_edit = request(
        "bob",
        "POST",
        f"/reports/{revision['report_id']}/edits",
        json={
            "expected_revision_id": revision["id"],
            "observed_review_id": None,
            "observed_approval_id": None,
        },
    )
    assert created_edit.status_code == 201, created_edit.text
    edit_id = created_edit.json()["data"]["id"]
    draft = created_edit.json()["data"]["draft"]
    draft["body"]["authored"]["analysis"] = "합성 검증용 사용자 편집"
    saved = request(
        "bob",
        "PUT",
        f"/edits/{edit_id}/draft",
        json={
            "expected_revision_id": revision["id"],
            "expected_draft_version": created_edit.json()["data"]["draft_version"],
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
            "section_ids": ["analysis"],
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
    assert adapter.call_roles == ["generation", "review", "review"]

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        attempts = [
            row
            for row in u.rows("job_attempts", usage_company_id=company["id"])
            if row["access_state"] == "active"
        ]
        billable_attempts = [
            row
            for row in attempts
            if row["usage_state"] in {"confirmed", "reserved", "unknown"}
        ]
        settled_attempts = [
            row for row in billable_attempts if row["usage_state"] == "confirmed"
        ]
        assert len(settled_attempts) == 3
        assert len(billable_attempts) == 3
        assert all(row["usage_user_id"] is None for row in settled_attempts)
        assert all(row["usage_actor_user_id"] == ids["bob"] for row in settled_attempts)
        assert all(row["actual_input_tokens"] == 100 for row in settled_attempts)
        assert all(row["actual_output_tokens"] == 20 for row in settled_attempts)
        assert all(row["actual_cost_microusd"] == 1 for row in settled_attempts)
        period_start = min(row["started_at"] for row in settled_attempts) - timedelta(
            seconds=1
        )
        period_end = u.timestamp
        expected_totals = {
            "confirmed_input_tokens": sum(
                row["actual_input_tokens"] for row in settled_attempts
            ),
            "confirmed_output_tokens": sum(
                row["actual_output_tokens"] for row in settled_attempts
            ),
            "confirmed_cost_microusd": sum(
                row["actual_cost_microusd"] for row in settled_attempts
            ),
            "reserved_cost_microusd": 0,
            "unknown_attempt_count": 0,
        }
        assert expected_totals["confirmed_cost_microusd"] == 3

    start_at = period_start.isoformat()
    end_at = period_end.isoformat()
    company_usage = request(
        "operator",
        "GET",
        f"/ops/companies/{company['id']}/usage",
        params={"start_at": start_at, "end_at": end_at},
    )
    assert company_usage.status_code == 200, company_usage.text
    usage_data = company_usage.json()["data"]
    assert usage_data["ai"]["coverage"] == "complete"
    assert {key: usage_data["ai"][key] for key in expected_totals} == expected_totals

    personal_usage = request(
        "operator",
        "GET",
        f"/ops/users/{ids['bob']}/ai-usage",
        params={"period_start": start_at, "period_end": end_at},
    )
    assert personal_usage.status_code == 200, personal_usage.text
    assert personal_usage.json()["data"]["coverage"] == "complete"
    assert not any(personal_usage.json()["data"]["ai"].values())

    loaded = request("bob", "GET", f"/reports/{revision['report_id']}")
    assert loaded.status_code == 200, loaded.text
    final_revision = loaded.json()["data"]["current_revision"]
    assert final_revision["body"]["data"]["authored"]["analysis"] == (
        "합성 검증용 사용자 편집"
    )
    assert final_revision["body"]["data"]["facts"] == original_facts
