from uuid import uuid4

from app.modules.settings.service import initialize
from app.platform.database.store import UnitOfWork
from app.workers.engine import claim, execute
from tests.test_company_workflows import _create, company_case

__all__ = ["company_case"]


def test_실제_AI_선택에서도_회사_비AI작업을_실행하고_회사_AI는_한도오류로_차단한다(
    company_case, monkeypatch
):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], "회사 작업 claim")
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        initialize(u, ids["alice"])
        template = u.add(
            "report_templates",
            template_key=f"company-job-{uuid4()}",
            schema={"title": "회사 보고", "sections": ["summary"]},
            version=1,
            enabled=True,
        )

    started = request(
        "alice",
        "POST",
        "/workflows",
        json={
            "template_id": template["id"],
            "source_ids": [],
            "input_modes": ["direct"],
            "work_context": {
                "kind": "company",
                "company_id": company["id"],
                "org_id": None,
            },
        },
    )
    assert started.status_code == 201, started.text
    run_id = started.json()["data"]["run"]["id"]
    chosen = request(
        "alice",
        "POST",
        f"/runs/{run_id}/inputs",
        json={"source_kind": "direct", "client_filename": "fixture.txt"},
    )
    assert chosen.status_code == 201, chosen.text
    input_id = chosen.json()["data"]["id"]
    raw = b"Company-owned source for a non-AI extraction job."
    reserved = request(
        "alice",
        "POST",
        "/uploads",
        json={
            "purpose": "input",
            "run_id": run_id,
            "input_id": input_id,
            "filename": "fixture.txt",
            "size_bytes": len(raw),
            "media_type": "text/plain",
            "owner": {"kind": "company", "company_id": company["id"]},
        },
    )
    assert reserved.status_code == 201, reserved.text
    upload_id = reserved.json()["data"]["id"]
    staged = request("alice", "PUT", f"/uploads/{upload_id}/content", content=raw)
    assert staged.status_code == 200, staged.text
    attached = request(
        "alice",
        "POST",
        f"/inputs/{input_id}/upload",
        json={"upload_id": upload_id},
    )
    assert attached.status_code == 202, attached.text

    original_config = runtime.config
    runtime.config = original_config.model_copy(update={"ai_adapter": "openai"})
    provider_calls = []
    monkeypatch.setattr(
        runtime.adapters,
        "generate",
        lambda *args, **kwargs: provider_calls.append("generate"),
    )
    try:
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            extraction = u.one("jobs", run_id=run_id, kind="extract_document")
        assert extraction is not None
        assert execute(runtime, extraction["id"])

        selected = request(
            "alice",
            "POST",
            f"/runs/{run_id}/input-selection/complete",
            json={"input_modes": ["direct"]},
        )
        assert selected.status_code == 200, selected.text
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            generation = u.one("jobs", run_id=run_id, kind="generate_report")
        assert generation is not None

        assert claim(runtime, generation["id"], "company-ai-policy-test") is None
    finally:
        runtime.config = original_config

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        extracted = u.get("jobs", extraction["id"])
        blocked = u.get("jobs", generation["id"])
        [attempt] = u.rows("job_attempts", job_id=generation["id"])
        run = u.get("workflow_runs", run_id)

    assert extracted["status"] == "succeeded"
    assert blocked["status"] == "blocked"
    assert blocked["error_code"] == "AI_PROVIDER_CONFIG_UNAVAILABLE"
    assert attempt["outcome"] == "failed"
    assert attempt["error_code"] == "AI_PROVIDER_CONFIG_UNAVAILABLE"
    assert attempt["usage_state"] == "not_started"
    assert attempt["effect_started_at"] is None
    assert run["status"] == "blocked"
    assert run["blocked_stage"] == "generation"
    assert provider_calls == []
