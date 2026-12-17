"""Pinned calculation inputs are checked through current workflow and file ACLs."""

from copy import deepcopy
from uuid import uuid4

import pytest

from app.bootstrap import COMMAND_KEY
from app.core.exceptions import AppError
from app.modules import document
from app.modules.settings.service import initialize
from app.modules.workflow import service as workflow
from app.platform.database.store import UnitOfWork
from app.use_cases.input_flow import select_input
from app.use_cases.workflow_flow import start_workflow
from app.workers.processing import _calculation_sources
from tests.test_company_calculation_templates import (
    _register_template,
)
from tests.test_company_purge import _import
from tests.test_company_workflows import (
    _create,
    _set_company_member,
    _set_company_team_member,
)

pytest_plugins = ["tests.test_company_workflows"]


def _grant_document_reader(request, runtime, company_id, document_id, user_id):
    with runtime.engine.begin() as connection:
        company = UnitOfWork(connection).get("companies", company_id)
    response = request(
        "alice",
        "PUT",
        f"/admin/companies/{company_id}/grants",
        json={
            "expected_company_revision": company["revision"],
            "resource_kind": "document",
            "resource_id": document_id,
            "user_id": user_id,
            "role": "reader",
            "active": True,
        },
    )
    assert response.status_code == 200, response.text


def _prepare_selected_input(
    company_case, *, template_scope="own-company", team_context=False
):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"계산 ACL 자료 {uuid4()}")
    _set_company_member(request, runtime, company["id"], ids["bob"], True)
    imported = _import(
        request,
        company["id"],
        b"task_id,date,state\nt1,2025-02-03,planned\n",
        revision=2,
    )
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        version = document.version_by_id(u, imported["version_id"])
        ref = u.get("file_refs", version["file_ref_id"])
        u.change(
            "file_refs",
            {"id": ref["id"]},
            filename="ledger.csv",
            media_type="text/csv",
        )

    team_id = None
    if team_context:
        with runtime.engine.begin() as connection:
            company_row = UnitOfWork(connection).get("companies", company["id"])
        created = request(
            "alice",
            "POST",
            f"/admin/companies/{company['id']}/teams",
            json={
                "expected_company_revision": company_row["revision"],
                "initial_admin_id": ids["alice"],
                "name": f"계산 소유 팀 {uuid4()}",
            },
        )
        assert created.status_code == 201, created.text
        team_id = created.json()["data"]["id"]
        _set_company_team_member(
            request, runtime, company["id"], team_id, ids["bob"], True
        )
    _grant_document_reader(
        request, runtime, company["id"], imported["document_id"], ids["bob"]
    )

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        registered = _register_template(
            u,
            company["id"] if template_scope == "own-company" else None,
            "declarative",
            runtime,
            ids["bob"],
        )
        initialize(u, ids["bob"])
        context = (
            {"kind": "team", "org_id": team_id}
            if team_id
            else {"kind": "company", "company_id": company["id"], "org_id": None}
        )
        token = COMMAND_KEY.set(f"calculation-source-review:{uuid4()}")
        try:
            started = start_workflow(
                u,
                ids["bob"],
                {
                    "work_context": context,
                    "template_id": registered["template"]["id"],
                    "input_modes": ["direct"],
                    "source_ids": [],
                    "scope_values": registered["scope"],
                    **registered["period"],
                },
                {},
                {},
                runtime,
            )
            run_id = started["run"]["id"]
            selected = select_input(
                u,
                ids["bob"],
                {
                    "source_kind": "company_library",
                    "company_document_version_id": imported["version_id"],
                    "role_id": "ledger",
                },
                {"run_id": run_id},
                {},
                runtime,
            )
            frozen = document.freeze_input_version(
                u, document.input_item_by_id(u, selected["id"])
            )
            frozen["source_snapshot"] = list(frozen["source_snapshot"])
            run = workflow.run_by_id(u, run_id)
            return {
                "request": request,
                "ids": ids,
                "runtime": runtime,
                "company": company,
                "imported": imported,
                "template": registered["template"],
                "run": run,
                "run_id": run_id,
                "input": selected,
                "frozen": frozen,
                "team_id": team_id,
            }
        finally:
            COMMAND_KEY.reset(token)


@pytest.mark.parametrize("template_scope", ["public", "own-company"])
def test_계산자료는_공용과_자사_양식에서_현재_파일권한으로_읽는다(
    company_case, template_scope
):
    case = _prepare_selected_input(company_case, template_scope=template_scope)
    with case["runtime"].engine.begin() as connection:
        u = UnitOfWork(connection)
        sources = _calculation_sources(u, case["run"], [case["frozen"]])
        assert len(sources) == 1
        assert sources[0]["version_id"] == case["imported"]["version_id"]
        assert sources[0]["filename"] == "ledger.csv"
        assert list(sources[0]["source_snapshot"]) == case["frozen"]["source_snapshot"]
        assert not u.rows("jobs", run_id=case["run_id"])


@pytest.mark.parametrize("revoke", ["grant", "member", "team"])
def test_계산입력은_선택후_회수된_회사권한을_다시_검사한다(company_case, revoke):
    case = _prepare_selected_input(company_case, team_context=revoke == "team")
    request, runtime, ids = case["request"], case["runtime"], case["ids"]
    if revoke == "grant":
        with runtime.engine.begin() as connection:
            company = UnitOfWork(connection).get("companies", case["company"]["id"])
        response = request(
            "alice",
            "PUT",
            f"/admin/companies/{case['company']['id']}/grants",
            json={
                "expected_company_revision": company["revision"],
                "resource_kind": "document",
                "resource_id": case["imported"]["document_id"],
                "user_id": ids["bob"],
                "role": "reader",
                "active": False,
            },
        )
        assert response.status_code == 200, response.text
    elif revoke == "member":
        _set_company_member(request, runtime, case["company"]["id"], ids["bob"], False)
    else:
        _set_company_team_member(
            request,
            runtime,
            case["company"]["id"],
            case["team_id"],
            ids["bob"],
            False,
        )

    with runtime.engine.begin() as connection:
        with pytest.raises(AppError) as denied:
            _calculation_sources(UnitOfWork(connection), case["run"], [case["frozen"]])
        assert denied.value.status == 404


@pytest.mark.parametrize("forgery", ["foreign-version", "cross-run-input", "snapshot"])
def test_계산자료는_다른회사버전_실행입력_또는_원본스냅샷을_거부한다(
    company_case, forgery
):
    case = _prepare_selected_input(company_case)
    runtime, request, ids = case["runtime"], case["request"], case["ids"]
    forged = deepcopy(case["frozen"])
    if forgery == "foreign-version":
        foreign_company = _create(
            request, ids["alice"], f"다른회사 계산 자료 {uuid4()}"
        )
        imported = _import(
            request,
            foreign_company["id"],
            b"foreign row",
            revision=1,
        )
        forged["version_id"] = imported["version_id"]
    elif forgery == "cross-run-input":
        _set_company_member(
            request, runtime, case["company"]["id"], ids["charlie"], True
        )
        _grant_document_reader(
            request,
            runtime,
            case["company"]["id"],
            case["imported"]["document_id"],
            ids["charlie"],
        )
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            initialize(u, ids["charlie"])
            token = COMMAND_KEY.set(f"other-calculation-run:{uuid4()}")
            try:
                other = start_workflow(
                    u,
                    ids["charlie"],
                    {
                        "work_context": case["run"]["work_context"],
                        "template_id": case["template"]["id"],
                        "input_modes": ["direct"],
                        "source_ids": [],
                        "scope_values": {},
                    },
                    {},
                    {},
                    runtime,
                )
                other_input = select_input(
                    u,
                    ids["charlie"],
                    {
                        "source_kind": "company_library",
                        "company_document_version_id": case["imported"]["version_id"],
                        "role_id": "ledger",
                    },
                    {"run_id": other["run"]["id"]},
                    {},
                    runtime,
                )
                forged["input_id"] = other_input["id"]
            finally:
                COMMAND_KEY.reset(token)
    else:
        forged["source_snapshot"] = ["forged-snapshot", *forged["source_snapshot"][1:]]

    with runtime.engine.begin() as connection:
        with pytest.raises(AppError) as denied:
            _calculation_sources(UnitOfWork(connection), case["run"], [forged])
        assert denied.value.status in {404, 409}
