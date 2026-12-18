"""회사 소유 팀의 직접 입력 저장 경계를 검증한다."""

from uuid import uuid4

import pytest

from app.bootstrap import COMMAND_KEY
from app.core.exceptions import AppError
from app.modules.document.service import _validate_run_context
from app.modules.settings.service import initialize
from app.platform.database.store import UnitOfWork
from app.use_cases.workflow_flow import start_workflow
from app.workers.engine import execute
from tests.test_company_calculation_templates import _register_template
from tests.test_company_workflows import (
    _create,
    _set_company_member,
    _set_company_team_member,
)

pytest_plugins = ["tests.test_company_workflows"]


def _start_company_team_run(company_case):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"입력 팀 회사 {uuid4()}")
    _set_company_member(request, runtime, company["id"], ids["bob"], True)
    with runtime.engine.begin() as connection:
        company = UnitOfWork(connection).get("companies", company["id"])
    created = request(
        "alice",
        "POST",
        f"/admin/companies/{company['id']}/teams",
        json={
            "expected_company_revision": company["revision"],
            "initial_admin_id": ids["alice"],
            "name": "입력 팀",
        },
    )
    assert created.status_code == 201, created.json()
    team_id = created.json()["data"]["id"]
    _set_company_team_member(request, runtime, company["id"], team_id, ids["bob"], True)

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        initialize(u, ids["bob"])
        template = _register_template(
            u, company["id"], "declarative", runtime, ids["bob"]
        )
        COMMAND_KEY.set(f"company-team-input-{uuid4()}")
        started = start_workflow(
            u,
            ids["bob"],
            {
                "template_id": template["template"]["id"],
                "input_modes": ["direct"],
                "source_ids": [],
                "work_context": {"kind": "team", "org_id": team_id},
            },
            {},
            {},
            runtime,
        )
        run = u.get("workflow_runs", started["run"]["id"])
    return request, ids, runtime, company, team_id, run


def _queue_direct_upload(request, ids, runtime, company, run):
    run_path = f"/runs/{run['id']}"
    selected = request(
        "bob",
        "POST",
        run_path + "/inputs",
        json={
            "source_kind": "direct",
            "client_filename": "ledger.csv",
            "role_id": "ledger",
        },
    )
    assert selected.status_code == 201, selected.json()
    item = selected.json()["data"]
    content = b"key,value\n1,2\n"
    reserved = request(
        "bob",
        "POST",
        "/uploads",
        json={
            "purpose": "input",
            "run_id": run["id"],
            "input_id": item["id"],
            "filename": "ledger.csv",
            "media_type": "text/csv",
            "size_bytes": len(content),
            "owner": {"kind": "company", "company_id": company["id"]},
        },
    )
    assert reserved.status_code == 201, reserved.json()
    upload_id = reserved.json()["data"]["id"]
    staged = request("bob", "PUT", f"/uploads/{upload_id}/content", content=content)
    assert staged.status_code == 200, staged.json()
    queued = request(
        "bob",
        "POST",
        f"/inputs/{item['id']}/upload",
        json={"upload_id": upload_id, "initial_classification": "L1"},
    )
    assert queued.status_code == 202, queued.json()
    with runtime.engine.begin() as connection:
        job = UnitOfWork(connection).one(
            "jobs", kind="extract_document", run_id=run["id"]
        )
    return item, job


def test_회사_소유팀의_직접입력을_팀맥락과_회사소유로_저장한다(company_case):
    request, ids, runtime, company, team_id, run = _start_company_team_run(company_case)
    item, job = _queue_direct_upload(request, ids, runtime, company, run)

    assert execute(runtime, job["id"])

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        stored = u.get("input_items", item["id"])
        document = u.get(
            "documents",
            u.get("document_versions", stored["document_version_id"])["document_id"],
        )
        assert stored["status"] == "valid"
        assert document["owner_id"] is None
        assert document["owner_company_id"] == company["id"]
        assert document["work_context"] == {"kind": "team", "org_id": team_id}


def test_회사_소유팀의_직접입력은_맥락변조를_거부한다(company_case):
    _, _, runtime, _, _, run = _start_company_team_run(company_case)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        row = u.get("workflow_runs", run["id"])
        wrong_context = {
            **row,
            "work_context": {
                "kind": "company",
                "company_id": str(uuid4()),
                "org_id": None,
            },
        }
        with pytest.raises(AppError) as error:
            _validate_run_context(u, wrong_context)
        assert error.value.info["code"] == "CLASSIFICATION_DENIED"
        assert error.value.status == 403


@pytest.mark.parametrize("revocation", ["team_retired", "member_revoked"])
def test_회사_소유팀의_직접입력은_현재팀권한이_사라지면_거부한다(
    company_case, revocation
):
    request, ids, runtime, company, team_id, run = _start_company_team_run(company_case)
    if revocation == "team_retired":
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            current_company = u.get("companies", company["id"])
            team = u.get("organizations", team_id)
        retired = request(
            "alice",
            "POST",
            f"/admin/companies/{company['id']}/teams/{team_id}/retire",
            json={
                "expected_company_revision": current_company["revision"],
                "expected_org_revision": team["revision"],
            },
        )
        assert retired.status_code == 200, retired.json()
    else:
        _set_company_team_member(
            request, runtime, company["id"], team_id, ids["bob"], False
        )

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        with pytest.raises(AppError) as error:
            _validate_run_context(u, u.get("workflow_runs", run["id"]))
        expected = (
            "CLASSIFICATION_DENIED"
            if revocation == "team_retired"
            else "RESOURCE_NOT_FOUND"
        )
        expected_status = 403 if revocation == "team_retired" else 404
        assert error.value.info["code"] == expected
        assert error.value.status == expected_status
