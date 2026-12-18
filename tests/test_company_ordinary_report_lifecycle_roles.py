"""일반 보고서 생명주기를 업무 소유자별로 검증한다."""

from datetime import timedelta
from uuid import uuid4

import pytest

from app.core.config import CompanyAIBudget
from app.platform.database.store import UnitOfWork
from tests.test_company_team_ordinary_lifecycle import (
    StubNativeReportAdapter,
    _finish_lifecycle,
    _register_public_ordinary_template,
)
from tests.test_company_workflows import _create, _set_company_member

pytest_plugins = ["tests.test_company_workflows"]


def _request_as_actor(request, actor_name):
    def send(alias, method, path, **kwargs):
        actor = actor_name if alias == "bob" else alias
        return request(actor, method, path, **kwargs)

    return send


def _create_company_team(request, runtime, company_id, admin_id):
    with runtime.engine.begin() as connection:
        company = UnitOfWork(connection).get("companies", company_id)
    created = request(
        "alice",
        "POST",
        f"/admin/companies/{company_id}/teams",
        json={
            "expected_company_revision": company["revision"],
            "initial_admin_id": admin_id,
            "name": f"일반 보고서 팀 {uuid4()}",
        },
    )
    assert created.status_code == 201, created.text
    return created.json()["data"]["id"]


def _start_ordinary_run(
    request,
    actor_name,
    actor_id,
    company_id,
    template_id,
    scenario,
    team_id=None,
):
    if scenario == "personal_user":
        context = {"kind": "personal"}
        completion_policy = "private_finalize"
        owner = None
    elif scenario == "company_team_admin":
        context = {"kind": "team", "org_id": team_id}
        completion_policy = "independent_review"
        owner = {"kind": "company", "company_id": company_id}
    else:
        context = {"kind": "company", "company_id": company_id, "org_id": None}
        completion_policy = "independent_review"
        owner = {"kind": "company", "company_id": company_id}

    started = request(
        actor_name,
        "POST",
        "/workflows",
        json={
            "work_context": context,
            "completion_policy": completion_policy,
            "template_id": template_id,
            "input_modes": ["direct"],
            "source_ids": [],
            "period_start": "2025-02-01T00:00:00+09:00",
            "period_end": "2025-03-01T00:00:00+09:00",
        },
    )
    assert started.status_code == 201, started.text
    run_id = started.json()["data"]["run"]["id"]
    content = b"Synthetic weekly update for ordinary report generation."
    filename = "weekly-update.txt"
    selected = request(
        actor_name,
        "POST",
        f"/runs/{run_id}/inputs",
        json={"source_kind": "direct", "client_filename": filename},
    )
    assert selected.status_code == 201, selected.text
    input_id = selected.json()["data"]["id"]
    upload_body = {
        "purpose": "input",
        "run_id": run_id,
        "input_id": input_id,
        "filename": filename,
        "media_type": "text/plain",
        "size_bytes": len(content),
    }
    if owner:
        upload_body["owner"] = owner
    uploaded = request(actor_name, "POST", "/uploads", json=upload_body)
    assert uploaded.status_code == 201, uploaded.text
    upload_id = uploaded.json()["data"]["id"]
    staged = request(
        actor_name, "PUT", f"/uploads/{upload_id}/content", content=content
    )
    assert staged.status_code == 200, staged.text
    attached = request(
        actor_name,
        "POST",
        f"/inputs/{input_id}/upload",
        json={"upload_id": upload_id, "initial_classification": "L1"},
    )
    assert attached.status_code == 202, attached.text
    completed = request(
        actor_name,
        "POST",
        f"/runs/{run_id}/input-selection/complete",
        json={"input_modes": ["direct"]},
    )
    assert completed.status_code == 200, completed.text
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


@pytest.mark.parametrize(
    ("scenario", "actor_name"),
    [
        ("personal_user", "charlie"),
        ("company_admin", "alice"),
        ("company_member", "bob"),
        ("company_team_admin", "alice"),
    ],
)
def test_일반양식_생명주기가_업무소유자별_원장에만_정산된다(
    company_case, scenario: str, actor_name: str
):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"일반 보고서 역할 {uuid4()}")
    _set_company_member(request, runtime, company["id"], ids["bob"], True)
    team_id = _create_company_team(request, runtime, company["id"], ids["alice"])
    actor_id = ids[actor_name]
    if scenario == "company_team_admin":
        with runtime.engine.begin() as connection:
            membership = UnitOfWork(connection).one(
                "org_memberships", org_id=team_id, user_id=actor_id, active=True
            )
        assert membership and membership["is_admin"]

    template = _register_public_ordinary_template(runtime)
    run_id = _start_ordinary_run(
        request,
        actor_name,
        actor_id,
        company["id"],
        template["id"],
        scenario,
        team_id,
    )
    adapter = _configure_fake_provider(runtime, company["id"])
    _finish_lifecycle(_request_as_actor(request, actor_name), runtime, run_id, adapter)

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        run = u.get("workflow_runs", run_id)
        jobs = u.rows("jobs", run_id=run_id)
        attempts = [
            row
            for row in u.rows("job_attempts", access_state="active")
            if row["job_id"] in {job["id"] for job in jobs}
        ]
        settled = [row for row in attempts if row["usage_state"] == "confirmed"]
        assert len(settled) == 3
        assert run["owner_id"] == (actor_id if scenario == "personal_user" else None)
        assert run["owner_company_id"] == (
            None if scenario == "personal_user" else company["id"]
        )
        expected_context = {
            "personal_user": {"kind": "personal"},
            "company_admin": {
                "kind": "company",
                "company_id": company["id"],
                "org_id": None,
            },
            "company_member": {
                "kind": "company",
                "company_id": company["id"],
                "org_id": None,
            },
            "company_team_admin": {"kind": "team", "org_id": team_id},
        }[scenario]
        assert run["work_context"] == expected_context
        if scenario == "personal_user":
            assert all(row["usage_user_id"] == actor_id for row in settled)
            assert all(row["usage_company_id"] is None for row in settled)
        else:
            assert all(row["usage_user_id"] is None for row in settled)
            assert all(row["usage_company_id"] == company["id"] for row in settled)
            assert all(row["usage_actor_user_id"] == actor_id for row in settled)
        assert all(row["actual_cost_microusd"] == 1 for row in settled)
        period_start = min(row["started_at"] for row in settled) - timedelta(seconds=1)
        period_end = u.timestamp

    dates = {
        "period_start": period_start.isoformat(),
        "period_end": period_end.isoformat(),
    }
    personal_usage = request(
        "operator", "GET", f"/ops/users/{actor_id}/ai-usage", params=dates
    )
    assert personal_usage.status_code == 200, personal_usage.text
    company_usage = request(
        "operator",
        "GET",
        f"/ops/companies/{company['id']}/usage",
        params={"start_at": dates["period_start"], "end_at": dates["period_end"]},
    )
    assert company_usage.status_code == 200, company_usage.text
    personal_total = personal_usage.json()["data"]["ai"]["confirmed_cost_microusd"]
    company_total = company_usage.json()["data"]["ai"]["confirmed_cost_microusd"]
    if scenario == "personal_user":
        assert personal_total == 3
        assert company_total == 0
    else:
        assert personal_total == 0
        assert company_total == 3
