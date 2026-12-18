"""회사 계산 결과가 초안 편집과 재검수 뒤에도 보존되는지 검증한다."""

import json
from pathlib import Path
from uuid import uuid4

import pytest

from app.core.config import CompanyAIBudget
from app.modules.report import AIResponse
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import sha
from app.workers.engine import execute
from tests.test_company_calculation_templates import _register_template
from tests.test_company_workflows import _create, _set_company_member

pytest_plugins = ["tests.test_company_workflows"]


class StubbedReportAdapter:
    """Return schema-valid outputs without opening a network connection."""

    def __init__(self):
        self.call_roles = []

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
        if on_request_started:
            on_request_started()
        if budget_role == "review":
            value = {"findings": []}
        else:
            contract = payload["template"]
            properties = contract["authored_schema"]["properties"]
            field_ids = list(
                dict.fromkeys(
                    [*contract["authored_schema"].get("required", []), self.field_id]
                )
            )

            def value_for(field_id):
                kind = properties[field_id]["type"]
                if kind == "string":
                    return "AI 초안 문장"
                if kind == "integer":
                    return 1
                if kind == "object":
                    return {"order": [], "rows": {}}
                raise AssertionError(f"unexpected authored field type: {kind}")

            evidence_key = next(iter(contract["evidence"]))
            value = {
                "values": [
                    {
                        "field_id": field_id,
                        "value_json": json.dumps(value_for(field_id)),
                        "evidence_keys": [evidence_key],
                    }
                    for field_id in field_ids
                ]
            }
        return AIResponse(value, 100, 20, f"stub-{len(self.call_roles)}")


@pytest.mark.parametrize(
    ("mode", "template_scope"),
    [
        ("declarative", "public"),
        ("declarative", "own-company"),
        ("domain", "public"),
        ("domain", "own-company"),
    ],
)
@pytest.mark.parametrize("revoke_before_worker", [False, True])
def test_계산사실은_회사보고서_편집과_재검수_후에도_보존된다(
    company_case, mode: str, template_scope: str, revoke_before_worker: bool
):
    from app.core.contracts import digest
    from app.platform.openai_report import OpenAIReportAdapter

    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"계산 생명주기 {uuid4()}")
    _set_company_member(request, runtime, company["id"], ids["bob"], True)
    actor_id = ids["bob"]

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        registered = _register_template(
            u,
            company["id"] if template_scope == "own-company" else None,
            mode,
            runtime,
            actor_id,
        )
        template = registered["template"]
        if template_scope == "public":
            source = b"public flow template source for calculation test"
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
        definition_path = (
            "personal_fixture.json"
            if mode == "declarative"
            else "D04-02-definition.json"
        )
        canonical_definition = json.loads(
            (
                Path(__file__).parents[1]
                / "tests"
                / "fixtures"
                / "reports"
                / definition_path
            ).read_text()
        )
        template_schema = canonical_definition
        template_schema["template_key"] = template["template_key"]
        template_schema["owner"] = (
            {"kind": "company", "company_id": company["id"]}
            if template_scope == "own-company"
            else {"kind": "public"}
        )
        u.change("report_templates", {"id": template["id"]}, schema=template_schema)
        template["schema"] = template_schema
        scope_values = registered["scope"]
        period = registered["period"]

    if mode == "declarative":
        filename, media_type, role_id = "tasks.csv", "text/csv", "tasks"
        input_bytes = (
            "task_id,date,state\n"
            "t1,2025-02-03T09:00:00+09:00,planned\n"
            "t2,2025-02-04T09:00:00+09:00,completed\n"
        ).encode()
        field_id = "analysis"
        section_id = "analysis"
        period = {
            "period_start": "2025-02-01T00:00:00+09:00",
            "period_end": "2025-03-01T00:00:00+09:00",
        }
    else:
        from tests.test_public_flow_template import _records

        filename, media_type = "investment.json", "application/json"
        role_id = "investment_documents_dataset"
        input_bytes = json.dumps(_records()[:2], ensure_ascii=False).encode()
        field_id = "weekly_summary"
        section_id = field_id
        scope_values = {"report_date": "2025-02-10"}
        period = {
            "period_start": "2025-02-03T00:00:00+09:00",
            "period_end": "2025-02-10T00:00:00+09:00",
        }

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
            **period,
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
            "role_id": role_id,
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
    selection = request(
        "bob",
        "POST",
        f"/runs/{run_id}/input-selection/complete",
        json={"input_modes": ["direct"]},
    )
    assert selection.status_code == 200, selection.text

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
    adapter.field_id = field_id
    runtime.adapters.llm = OpenAIReportAdapter(runtime.config)
    runtime.adapters.llm._call = adapter._call

    if revoke_before_worker:
        _set_company_member(request, runtime, company["id"], actor_id, False)
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            extraction = u.one("jobs", run_id=run_id, kind="extract_document")
        assert extraction and not execute(runtime, extraction["id"])
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            failed_extraction = u.get("jobs", extraction["id"])
            assert failed_extraction["status"] == "cancelled"
            assert not u.rows("jobs", run_id=run_id, kind="generate_report")
            assert not u.rows("report_revisions", run_id=run_id)
            assert not any(
                attempt["usage_state"] is not None
                for attempt in u.rows("job_attempts", usage_company_id=company["id"])
            )
        assert adapter.call_roles == []
        return

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        extraction = u.one("jobs", run_id=run_id, kind="extract_document")
    assert extraction and execute(runtime, extraction["id"])
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        generation = u.one("jobs", run_id=run_id, kind="generate_report")
    assert generation, "generation job was not created"
    generation_succeeded = execute(runtime, generation["id"])
    if not generation_succeeded:
        with runtime.engine.begin() as connection:
            error_info = UnitOfWork(connection).get("jobs", generation["id"])[
                "error_info"
            ]
        pytest.fail(f"generation worker failed: {error_info}")

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        revision = u.one("report_revisions", run_id=run_id)
        original_body = revision["body"]
        original_facts = original_body["data"]["facts"]
        original_provenance = original_body["data"]["provenance"]
        plan_digest = digest(template["schema"]["calculation_plan"])
        assert original_provenance
        if mode == "declarative":
            assert original_facts["planned_count"]["value"] == 2
            assert original_facts["completed_count"]["value"] == 1
            assert original_facts["completion_rate"]["value"] == "50"
        else:
            assert original_facts["document_count"]["value"] == 2
            assert original_facts["documents"]["order"] == ["DOC_0001", "DOC_0002"]
            assert original_facts["previous_document_count"]["value"] == 0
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
    draft["body"]["authored"][field_id] = "사용자 편집 내용"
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
            "section_ids": [section_id],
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
    final_revision = loaded.json()["data"]["current_revision"]
    assert final_revision["body"]["data"]["authored"][field_id] == "사용자 편집 내용"
    assert final_revision["body"]["data"]["facts"] == original_facts
    assert final_revision["body"]["data"]["provenance"] == original_provenance
    assert adapter.call_roles == ["generation", "review", "review"]

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        persisted_template = u.get("report_templates", template["id"])
        assert digest(persisted_template["schema"]["calculation_plan"]) == plan_digest
        attempts = [
            row
            for row in u.rows("job_attempts", usage_company_id=company["id"])
            if row["usage_state"] is not None
        ]
        assert len(attempts) == 3
        assert all(row["usage_state"] == "confirmed" for row in attempts)
        assert all(row["actual_cost_microusd"] > 0 for row in attempts)
