"""회사 관리자와 회사 소속 팀 관리자의 계산형 보고서 생명주기를 검증한다."""

from uuid import uuid4

import pytest

from app.platform.database.store import UnitOfWork
from tests.test_company_team_personal_ai_lifecycle import (
    _complete_report_lifecycle,
    _prepare_run,
    _register_public_template,
    _set_stub_provider,
)
from tests.test_company_workflows import (
    _create,
    _set_company_member,
)

pytest_plugins = ["tests.test_company_workflows"]


@pytest.mark.parametrize("actor_role", ["company_admin", "company_team_admin"])
def test_회사관리자와_팀관리자의_계산보고서는_회사예산에_귀속된다(
    company_case, actor_role: str
):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"계산 역할 생명주기 {uuid4()}")
    actor = "alice"
    context_kind = "company"
    org_id = None

    if actor_role == "company_team_admin":
        _set_company_member(request, runtime, company["id"], ids["bob"], True)
        with runtime.engine.begin() as connection:
            current = UnitOfWork(connection).get("companies", company["id"])
        created_team = request(
            "alice",
            "POST",
            f"/admin/companies/{company['id']}/teams",
            json={
                "expected_company_revision": current["revision"],
                "initial_admin_id": ids["bob"],
                "name": f"계산 팀 관리자 {uuid4()}",
            },
        )
        assert created_team.status_code == 201, created_team.text
        org_id = created_team.json()["data"]["id"]
        actor = "bob"
        context_kind = "team"
        with runtime.engine.begin() as connection:
            membership = UnitOfWork(connection).one(
                "org_memberships",
                org_id=org_id,
                user_id=ids[actor],
                active=True,
                is_admin=True,
            )
        assert membership is not None

    with runtime.engine.begin() as connection:
        template, scope = _register_public_template(
            UnitOfWork(connection), runtime, ids[actor]
        )

    run_id = _prepare_run(
        request,
        actor,
        company["id"],
        template["id"],
        scope,
        context_kind,
        org_id,
    )
    adapter = _set_stub_provider(runtime, company["id"])
    revision = _complete_report_lifecycle(request, runtime, actor, run_id, adapter)

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        run = u.get("workflow_runs", run_id)
        work = u.get("workflows", run["workflow_id"])
        run_jobs = u.rows("jobs", run_id=run_id)
        job_ids = {job["id"] for job in run_jobs}
        attempts = [
            attempt
            for attempt in u.rows("job_attempts", access_state="active")
            if attempt["job_id"] in job_ids and attempt["usage_state"] == "confirmed"
        ]

    assert run["owner_id"] is None
    assert run["owner_company_id"] == company["id"]
    assert work["owner_id"] is None
    assert work["owner_company_id"] == company["id"]
    if context_kind == "team":
        assert run["work_context"] == {"kind": "team", "org_id": org_id}
        assert work["work_context"] == run["work_context"]
    else:
        assert run["work_context"] == {
            "kind": "company",
            "company_id": company["id"],
            "org_id": None,
        }

    assert len(attempts) == 3
    assert all(attempt["usage_company_id"] == company["id"] for attempt in attempts)
    assert all(attempt["usage_actor_user_id"] == ids[actor] for attempt in attempts)
    assert all(attempt["usage_user_id"] is None for attempt in attempts)
    assert all(attempt["actual_cost_microusd"] > 0 for attempt in attempts)

    start = min(attempt["started_at"] for attempt in attempts).isoformat()
    end = u.timestamp.isoformat()
    company_usage = request(
        "operator",
        "GET",
        f"/ops/companies/{company['id']}/usage",
        params={"start_at": start, "end_at": end},
    )
    assert company_usage.status_code == 200, company_usage.text
    assert company_usage.json()["data"]["ai"]["confirmed_cost_microusd"] == sum(
        attempt["actual_cost_microusd"] for attempt in attempts
    )
    assert revision["report_id"]
