from datetime import timedelta
from uuid import uuid4

from app.modules.settings.service import initialize
from app.platform.database.store import UnitOfWork
from tests.test_company_workflows import _create, company_case

__all__ = ["company_case"]


def test_company_summary_counts_latest_state_once_for_each_workflow(company_case):
    request, users, runtime = company_case
    company = _create(request, users["alice"], "업무 집계 회사")["id"]
    other = _create(request, users["bob"], "독립 회사")["id"]
    team_response = request(
        "alice",
        "POST",
        f"/admin/companies/{company}/teams",
        json={
            "expected_company_revision": 1,
            "initial_admin_id": users["alice"],
            "name": "현장팀",
        },
    )
    assert team_response.status_code == 201, team_response.text
    team = team_response.json()["data"]["id"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        initialize(u, users["alice"])
        template = u.add(
            "report_templates",
            template_key="summary-test",
            version=1,
            enabled=True,
            schema={"title": "업무", "sections": ["진행"]},
        )

    context = {"kind": "company", "company_id": company, "org_id": team}
    started = request(
        "alice",
        "POST",
        "/workflows",
        json={
            "work_context": context,
            "template_id": template["id"],
            "source_ids": [],
            "input_modes": ["direct"],
        },
    )
    assert started.status_code == 201, started.text
    run_id = started.json()["data"]["run"]["id"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        run = u.get("workflow_runs", run_id)
        start = u.get("workflows", run["workflow_id"])["created_at"]
        end = start + timedelta(seconds=1)
        u.add(
            "workflow_runs",
            **{
                **run,
                "id": str(uuid4()),
                "created_at": run["created_at"] - timedelta(minutes=1),
                "status": "ended",
            },
        )
        for scope, created in [(company, start), (company, end), (other, start)]:
            u.add(
                "workflows",
                owner_kind="company",
                owner_company_id=scope,
                start_key=str(uuid4()),
                created_at=created,
                work_context={"kind": "company", "company_id": scope},
            )
        u.add(
            "workflows",
            owner_id=users["alice"],
            start_key=str(uuid4()),
            created_at=start,
        )

    path = f"/admin/companies/{company}/work-summary"
    period = {"start_at": start.isoformat(), "end_at": end.isoformat()}

    def query(actor, **overrides):
        return request(actor, "GET", path, params={**period, **overrides})

    response = query("alice")
    assert response.status_code == 200, response.text
    summary = response.json()["data"]
    assert summary["company_id"] == company and summary["org_id"] is None
    assert summary["counts_by_status"] == {"collecting": 1, "unassigned": 1}
    scoped = query("alice", org_id=team)
    assert scoped.status_code == 200, scoped.text
    assert scoped.json()["data"]["counts_by_status"] == {"collecting": 1}
    assert query("bob").status_code == 404
    assert query("alice", org_id=str(uuid4())).status_code == 404
    assert query("alice", end_at=start.isoformat()).status_code == 422
