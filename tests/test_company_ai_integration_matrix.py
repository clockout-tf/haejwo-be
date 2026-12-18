"""Company AI support matrix; these cases cover start authorization only."""

from uuid import uuid4

import pytest

from app.bootstrap import COMMAND_KEY
from app.core.exceptions import AppError
from app.modules.settings.service import initialize
from app.modules.workflow import service as workflow
from app.platform.database.store import UnitOfWork
from app.use_cases.workflow_flow import start_workflow
from tests.test_company_calculation_templates import _register_template
from tests.test_company_workflows import (
    _create,
    _set_company_member,
    _set_company_team_member,
    company_case,
)

__all__ = ["company_case"]


def _company_and_teams(request, ids, runtime):
    company = _create(request, ids["alice"], f"AI matrix {uuid4()}")
    foreign_company = _create(request, ids["charlie"], f"외부 회사 {uuid4()}")
    for actor_id in (ids["bob"], ids["charlie"]):
        _set_company_member(request, runtime, company["id"], actor_id, True)

    def create_team(name, member_id):
        with runtime.engine.begin() as connection:
            company_row = UnitOfWork(connection).get("companies", company["id"])
        response = request(
            "alice",
            "POST",
            f"/admin/companies/{company['id']}/teams",
            json={
                "expected_company_revision": company_row["revision"],
                "initial_admin_id": ids["alice"],
                "name": name,
            },
        )
        assert response.status_code == 201, response.text
        team_id = response.json()["data"]["id"]
        _set_company_team_member(
            request, runtime, company["id"], team_id, member_id, True
        )
        return team_id

    main_team = create_team("검증 팀", ids["bob"])
    other_team = create_team("별도 팀", ids["charlie"])
    return company, foreign_company, main_team, other_team


def _register_ordinary_template(u, owner_company_id):
    return u.add(
        "report_templates",
        template_key=f"ai-matrix-ordinary-{uuid4()}",
        owner_id=None,
        owner_company_id=owner_company_id,
        owner_kind="company" if owner_company_id else None,
        schema={"title": "AI 검증 보고서", "sections": ["summary"]},
        version=1,
        enabled=True,
    )


@pytest.mark.parametrize("template_category", ["ordinary", "calculation"])
@pytest.mark.parametrize(
    "scenario",
    [
        "personal_user",
        "company_admin",
        "company_member",
        "company_team_admin",
        "company_team_member",
        "unauthorized_other_team",
        "other_company",
        "budget_exceeded",
    ],
)
def test_조건별_양식시작_권한을_검증한다(
    company_case, scenario: str, template_category: str
):
    """One of the 16 cells; worker generation/check/recheck is separate evidence."""
    request, ids, runtime = company_case
    company, foreign_company, main_team, _ = _company_and_teams(request, ids, runtime)
    actor_name = {
        "personal_user": "bob",
        "company_admin": "alice",
        "company_member": "bob",
        "company_team_admin": "alice",
        "company_team_member": "bob",
        "unauthorized_other_team": "charlie",
        "other_company": "alice",
        "budget_exceeded": "bob",
    }[scenario]
    actor_id = ids[actor_name]
    target_company_id = (
        foreign_company["id"] if scenario == "other_company" else company["id"]
    )

    if scenario == "personal_user":
        context = {"kind": "personal"}
        template_scope = "public"
    elif scenario in {
        "company_team_admin",
        "company_team_member",
        "unauthorized_other_team",
    }:
        context = {"kind": "team", "org_id": main_team}
        template_scope = "own-company"
    else:
        context = {
            "kind": "company",
            "company_id": target_company_id,
            "org_id": None,
        }
        template_scope = "public" if scenario == "company_member" else "own-company"

    # Across the eight calculation cells, cover both plan types and both template scopes.
    calculation_variant = {
        "personal_user": ("declarative", "public"),
        "company_admin": ("domain", "public"),
        "company_member": ("declarative", "own-company"),
        "company_team_admin": ("domain", "own-company"),
        "company_team_member": ("declarative", "public"),
        "unauthorized_other_team": ("domain", "own-company"),
        "other_company": ("declarative", "own-company"),
        "budget_exceeded": ("domain", "public"),
    }[scenario]
    if template_category == "calculation":
        mode, template_scope = calculation_variant
    else:
        mode = "none"
        template_scope = "public"

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        initialize(u, actor_id)
        owner_company_id = (
            target_company_id if template_scope == "own-company" else None
        )
        template_owner_id = ids["charlie"] if scenario == "other_company" else actor_id
        if template_category == "ordinary":
            template = _register_ordinary_template(u, owner_company_id)
            scope = {}
            period = {}
        else:
            registered = _register_template(
                u,
                owner_company_id,
                mode,
                runtime,
                template_owner_id,
            )
            template = registered["template"]
            scope = registered["scope"]
            period = registered["period"]
        command_token = COMMAND_KEY.set(f"company-ai-matrix:{uuid4()}")
        try:
            body = {
                "work_context": context,
                "template_id": template["id"],
                "input_modes": ["direct"],
                "source_ids": [],
                "scope_values": scope,
                **period,
            }
            if scenario == "personal_user":
                body["completion_policy"] = "private_finalize"

            denied = scenario in {"unauthorized_other_team", "other_company"}
            if denied:
                prior_runs = len(u.rows("workflow_runs"))
                prior_jobs = len(u.rows("jobs"))
                with pytest.raises(AppError) as error:
                    start_workflow(u, actor_id, body, {}, {}, runtime)
                assert error.value.status == 404
                assert len(u.rows("workflow_runs")) == prior_runs
                assert len(u.rows("jobs")) == prior_jobs
                return

            started = start_workflow(u, actor_id, body, {}, {}, runtime)
            run = u.get("workflow_runs", started["run"]["id"])
            if scenario == "personal_user":
                assert run["owner_id"] == actor_id
                assert run["owner_company_id"] is None
            else:
                assert run["owner_id"] is None
                assert run["owner_company_id"] == company["id"]
            if scenario in {"company_team_admin", "company_team_member"}:
                assert run["work_context"] == context
            workflow.end_run(u, actor_id, {}, {"run_id": run["id"]}, {}, runtime)
        finally:
            COMMAND_KEY.reset(command_token)
