"""실제 worker 실행에서 회사 AI 실행 슬롯 직렬화를 검증한다."""

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from uuid import uuid4

from app.core.config import CompanyAIBudget
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import sha
from app.workers.engine import execute
from tests.test_company_calculation_lifecycle_stub import StubbedReportAdapter
from tests.test_company_calculation_templates import _register_template
from tests.test_company_workflows import _create, _set_company_member

pytest_plugins = ["tests.test_company_workflows"]


def _register_public_template(u, runtime, actor_id):
    registered = _register_template(u, None, "declarative", runtime, actor_id)
    template = registered["template"]
    source = b"synthetic public template source for worker slot test"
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


def _prepare_run(request, actor, company_id, template_id, scope):
    started = request(
        actor,
        "POST",
        "/workflows",
        json={
            "work_context": {
                "kind": "company",
                "company_id": company_id,
                "org_id": None,
            },
            "completion_policy": "independent_review",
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
    data = (
        "task_id,date,state\n"
        "t1,2025-02-03T09:00:00+09:00,planned\n"
        "t2,2025-02-04T09:00:00+09:00,completed\n"
    ).encode()
    selected = request(
        actor,
        "POST",
        f"/runs/{run_id}/inputs",
        json={
            "source_kind": "direct",
            "client_filename": "tasks.csv",
            "role_id": "tasks",
        },
    )
    assert selected.status_code == 201, selected.text
    input_id = selected.json()["data"]["id"]
    upload = request(
        actor,
        "POST",
        "/uploads",
        json={
            "purpose": "input",
            "run_id": run_id,
            "input_id": input_id,
            "filename": "tasks.csv",
            "media_type": "text/csv",
            "size_bytes": len(data),
            "owner": {"kind": "company", "company_id": company_id},
        },
    )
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


def test_회사_서로다른_업무의_worker_실행은_provider_진입을_직렬화한다(
    company_case,
):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"팀 실행 직렬화 {uuid4()}")
    for actor in ("bob", "charlie"):
        _set_company_member(request, runtime, company["id"], ids[actor], True)

    with runtime.engine.begin() as connection:
        template, scope = _register_public_template(
            UnitOfWork(connection), runtime, ids["bob"]
        )

    runs = {
        actor: _prepare_run(
            request,
            actor,
            company["id"],
            template["id"],
            scope,
        )
        for actor in ("bob", "charlie")
    }
    for run_id in runs.values():
        with runtime.engine.begin() as connection:
            extraction = UnitOfWork(connection).one(
                "jobs", run_id=run_id, kind="extract_document"
            )
        assert extraction and execute(runtime, extraction["id"])

    adapter = _set_stub_provider(runtime, company["id"])
    provider_entered = Event()
    release_provider = Event()
    original_call = adapter._call
    provider_calls = []

    def blocking_call(
        model,
        payload,
        schema,
        instruction,
        *,
        budget_role="generation",
        on_request_started=None,
    ):
        provider_calls.append(budget_role)
        if on_request_started:
            on_request_started()
        if budget_role == "generation":
            provider_entered.set()
            assert release_provider.wait(timeout=10), "provider release timed out"
        return original_call(
            model,
            payload,
            schema,
            instruction,
            budget_role=budget_role,
        )

    runtime.adapters.llm._call = blocking_call
    with runtime.engine.begin() as connection:
        generation_jobs = {
            actor: UnitOfWork(connection).one(
                "jobs", run_id=run_id, kind="generate_report"
            )
            for actor, run_id in runs.items()
        }
    assert all(generation_jobs.values())

    with ThreadPoolExecutor(max_workers=1) as executor:
        first = executor.submit(execute, runtime, generation_jobs["bob"]["id"])
        try:
            assert provider_entered.wait(timeout=10), (
                "first provider call did not start"
            )
            second_result = execute(runtime, generation_jobs["charlie"]["id"])
            assert second_result is False
            assert provider_calls == ["generation"]
            with runtime.engine.begin() as connection:
                u = UnitOfWork(connection)
                waiting_job = u.get("jobs", generation_jobs["charlie"]["id"])
                attempts = u.rows("job_attempts", job_id=waiting_job["id"])
            assert waiting_job["status"] == "pending"
            assert attempts == []
        finally:
            release_provider.set()

        assert first.result(timeout=10) is True

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        first_attempts = u.rows("job_attempts", job_id=generation_jobs["bob"]["id"])
        second_attempts = u.rows(
            "job_attempts", job_id=generation_jobs["charlie"]["id"]
        )
    assert len(first_attempts) == 1
    assert first_attempts[0]["usage_company_id"] == company["id"]
    assert first_attempts[0]["usage_state"] == "confirmed"
    assert second_attempts == []
    assert provider_calls == ["generation"]
