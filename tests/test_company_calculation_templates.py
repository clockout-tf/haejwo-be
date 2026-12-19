"""Company flow_v2 calculation templates keep scope and input contracts."""

from uuid import uuid4

import pytest

from app.bootstrap import COMMAND_KEY
from app.core.exceptions import AppError
from app.modules.settings.service import initialize
from app.modules.workflow import service as workflow
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import create_ref, sha
from app.use_cases.input_flow import close_selection, select_input
from app.use_cases.workflow_flow import start_workflow
from tests.test_company_purge import _import
from tests.test_company_workflows import (
    _create,
    _set_company_member,
    _set_company_team_member,
)

pytest_plugins = ["tests.test_company_workflows"]


def _flow_schema(mode: str) -> dict:
    plan = {"mode": mode}
    scope_schema = {
        "type": "object",
        "properties": {},
        "required": [],
        "additionalProperties": False,
    }
    scope = {}
    period = {}
    if mode == "declarative":
        plan["input_roles"] = [{"id": "ledger", "required": True, "formats": ["csv"]}]
    if mode == "domain":
        plan.update(
            module_key="d04-02",
            rule_version=1,
            input_roles=[
                {
                    "id": "investment_documents_dataset",
                    "required": True,
                    "formats": ["json"],
                }
            ],
        )
        scope_schema["properties"] = {"report_date": {"type": "string"}}
        scope_schema["required"] = ["report_date"]
        scope = {"report_date": "2025-01-08"}
        period = {
            "period_start": "2024-12-30T00:00:00+09:00",
            "period_end": "2025-01-06T00:00:00+09:00",
        }
    return {
        "title": f"회사 계산 {mode}",
        "template_key": "D04-02" if mode == "domain" else f"company-{mode}",
        "definition_format": "flow_v2",
        "calculation_plan": plan,
        "scope_schema": scope_schema,
        "scope": scope,
        "period": period,
    }


def _register_template(
    u, company_id: str | None, mode: str, runtime, owner_id: str
) -> dict:
    schema = _flow_schema(mode)
    scope = schema.pop("scope")
    period = schema.pop("period")
    template = u.add(
        "report_templates",
        template_key=schema["template_key"],
        owner_id=None,
        owner_company_id=company_id,
        owner_kind="company" if company_id else None,
        schema=schema,
        version=1,
        enabled=True,
    )
    if company_id:
        source = b"immutable company flow template source"
        ref = create_ref(
            u,
            runtime.storage,
            owner_id,
            "report_template",
            template["id"],
            "source.pdf",
            "application/pdf",
            source,
            company_id=company_id,
        )
        u.add(
            "report_template_assets",
            template_id=template["id"],
            asset_role="source",
            object_key=None,
            file_ref_id=ref["id"],
            filename="source.pdf",
            media_type="application/pdf",
            sha256=sha(source),
            size_bytes=len(source),
            asset_key="source",
        )
    return {"template": template, "scope": scope, "period": period}


@pytest.mark.parametrize("mode", ["none", "declarative", "domain"])
@pytest.mark.parametrize("template_scope", ["public", "own-company"])
def test_회사_flow_v2는_공용과_자사_계산모드를_시작한다(
    company_case, mode: str, template_scope: str
):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"계산 시작 {uuid4()}")
    _set_company_member(request, runtime, company["id"], ids["bob"], True)

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        initialize(u, ids["bob"])
        scope_id = company["id"] if template_scope == "own-company" else None
        registered = _register_template(u, scope_id, mode, runtime, ids["bob"])
        COMMAND_KEY.set(f"issue261-{uuid4()}")
        result = start_workflow(
            u,
            ids["bob"],
            {
                "work_context": {
                    "kind": "company",
                    "company_id": company["id"],
                    "org_id": None,
                },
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
        run = u.one("workflow_runs", id=result["run"]["id"])
        assert run["owner_company_id"] == company["id"]
        assert result["run"]["input_modes"] == ["direct"]
        workflow.end_run(
            u,
            ids["bob"],
            {},
            {"run_id": result["run"]["id"]},
            {},
            runtime,
        )


def test_회사_flow_v2는_타사_계산양식을_선택할_수_없다(company_case):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"계산 범위 {uuid4()}")
    foreign = _create(request, ids["charlie"], f"타사 계산 범위 {uuid4()}")
    _set_company_member(request, runtime, company["id"], ids["bob"], True)

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        initialize(u, ids["bob"])
        registered = _register_template(
            u, foreign["id"], "declarative", runtime, ids["charlie"]
        )
        COMMAND_KEY.set(f"issue261-foreign-{uuid4()}")
        with pytest.raises(AppError) as error:
            start_workflow(
                u,
                ids["bob"],
                {
                    "work_context": {
                        "kind": "company",
                        "company_id": company["id"],
                        "org_id": None,
                    },
                    "template_id": registered["template"]["id"],
                    "input_modes": ["direct"],
                    "source_ids": [],
                },
                {},
                {},
                runtime,
            )
        assert error.value.status == 404


def test_회사소유_팀_context는_회사_계산양식을_사용하고_팀범위를_유지한다(
    company_case,
):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"회사 팀 계산 {uuid4()}")
    _set_company_member(request, runtime, company["id"], ids["bob"], True)
    _set_company_member(request, runtime, company["id"], ids["charlie"], True)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        current_company = u.get("companies", company["id"])
    created_team = request(
        "alice",
        "POST",
        f"/admin/companies/{company['id']}/teams",
        json={
            "expected_company_revision": current_company["revision"],
            "initial_admin_id": ids["alice"],
            "name": "계산 팀",
        },
    )
    assert created_team.status_code == 201, created_team.text
    org_id = created_team.json()["data"]["id"]
    _set_company_team_member(request, runtime, company["id"], org_id, ids["bob"], True)

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        initialize(u, ids["bob"])
        registered = _register_template(
            u, company["id"], "declarative", runtime, ids["bob"]
        )
        COMMAND_KEY.set(f"issue261-company-team-{uuid4()}")
        started = start_workflow(
            u,
            ids["bob"],
            {
                "work_context": {"kind": "team", "org_id": org_id},
                "template_id": registered["template"]["id"],
                "input_modes": ["direct"],
                "source_ids": [],
            },
            {},
            {},
            runtime,
        )
        run = u.one("workflow_runs", id=started["run"]["id"])
        assert run["owner_id"] is None
        assert run["owner_company_id"] == company["id"]
        assert run["assignee_user_id"] == ids["bob"]
        assert run["work_context"] == {"kind": "team", "org_id": org_id}
        run_id = run["id"]
    assert request("charlie", "GET", f"/runs/{run_id}").status_code == 404
    assert request("alice", "GET", f"/runs/{run_id}").status_code == 200
    assert (
        request(
            "charlie",
            "POST",
            f"/runs/{run_id}/inputs",
            json={"source_kind": "direct", "client_filename": "company.csv"},
        ).status_code
        == 404
    )


def test_회사_구성원의_명시적_개인_context는_개인소유를_유지한다(company_case):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"개인 맥락 유지 {uuid4()}")
    _set_company_member(request, runtime, company["id"], ids["bob"], True)

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        initialize(u, ids["bob"])
        registered = _register_template(u, None, "none", runtime, ids["bob"])
        COMMAND_KEY.set(f"issue261-personal-{uuid4()}")
        started = start_workflow(
            u,
            ids["bob"],
            {
                "work_context": {"kind": "personal"},
                "completion_policy": "private_finalize",
                "template_id": registered["template"]["id"],
                "input_modes": ["direct"],
                "source_ids": [],
            },
            {},
            {},
            runtime,
        )
        run = u.one("workflow_runs", id=started["run"]["id"])
        assert run["owner_id"] == ids["bob"]
        assert run["owner_company_id"] is None
        assert run["work_context"] == {"kind": "personal"}
        workflow.end_run(
            u,
            ids["bob"],
            {},
            {"run_id": run["id"]},
            {},
            runtime,
        )


def test_독립팀_context는_사용자소유를_유지한다(company_case):
    request, ids, runtime = company_case
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        initialize(u, ids["bob"])
        team = u.add("organizations", company_id=None, name="독립팀", revision=1)
        u.add(
            "org_memberships",
            org_id=team["id"],
            user_id=ids["bob"],
            active=True,
            is_admin=True,
        )
        template = u.add(
            "report_templates",
            template_key=f"issue261-independent-{uuid4()}",
            owner_id=None,
            owner_company_id=None,
            schema={"title": "독립 팀", "sections": ["summary"]},
            version=1,
            enabled=True,
        )
        COMMAND_KEY.set(f"issue261-independent-team-{uuid4()}")
        started = start_workflow(
            u,
            ids["bob"],
            {
                "work_context": {"kind": "team", "org_id": team["id"]},
                "completion_policy": "independent_review",
                "template_id": template["id"],
                "input_modes": ["direct"],
                "source_ids": [],
            },
            {},
            {},
            runtime,
        )
        run = u.one("workflow_runs", id=started["run"]["id"])
        assert run["owner_id"] == ids["bob"]
        assert run["owner_company_id"] is None
        assert run["work_context"] == {"kind": "team", "org_id": team["id"]}
        workflow.end_run(
            u,
            ids["bob"],
            {},
            {"run_id": run["id"]},
            {},
            runtime,
        )


def test_회사_계산입력은_역할과_형식을_검증하고_역할중복을_막는다(company_case):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"계산 입력 {uuid4()}")
    _set_company_member(request, runtime, company["id"], ids["bob"], True)

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        initialize(u, ids["bob"])
        registered = _register_template(
            u, company["id"], "declarative", runtime, ids["bob"]
        )
        COMMAND_KEY.set(f"issue261-input-{uuid4()}")
        started = start_workflow(
            u,
            ids["bob"],
            {
                "work_context": {
                    "kind": "company",
                    "company_id": company["id"],
                    "org_id": None,
                },
                "template_id": registered["template"]["id"],
                "input_modes": ["direct"],
                "source_ids": [],
            },
            {},
            {},
            runtime,
        )
        run_id = started["run"]["id"]
        with pytest.raises(AppError) as wrong_role:
            select_input(
                u,
                ids["bob"],
                {
                    "source_kind": "direct",
                    "client_filename": "ledger.csv",
                    "role_id": "unknown",
                },
                {"run_id": run_id},
                {},
                runtime,
            )
        assert wrong_role.value.status == 422

        with pytest.raises(AppError) as wrong_format:
            select_input(
                u,
                ids["bob"],
                {
                    "source_kind": "direct",
                    "client_filename": "ledger.pdf",
                    "role_id": "ledger",
                },
                {"run_id": run_id},
                {},
                runtime,
            )
        assert wrong_format.value.status == 422

        with pytest.raises(AppError) as missing_required_role:
            close_selection(
                u,
                ids["bob"],
                {"input_modes": ["direct"]},
                {"run_id": run_id},
                {},
                runtime,
            )
        assert missing_required_role.value.status == 422

        selected = select_input(
            u,
            ids["bob"],
            {
                "source_kind": "direct",
                "client_filename": "ledger.csv",
                "role_id": "ledger",
            },
            {"run_id": run_id},
            {},
            runtime,
        )
        assert selected["role_id"] == "ledger"
        with pytest.raises(AppError) as duplicate:
            select_input(
                u,
                ids["bob"],
                {
                    "source_kind": "direct",
                    "client_filename": "second.csv",
                    "role_id": "ledger",
                },
                {"run_id": run_id},
                {},
                runtime,
            )
        assert duplicate.value.status == 422


def test_회사_공용문서입력은_계산역할에_연결된다(company_case):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"공용 문서 계산 {uuid4()}")
    _set_company_member(request, runtime, company["id"], ids["bob"], True)
    imported = _import(
        request,
        company["id"],
        b"date,amount\n2026-12-01,125\n",
        revision=2,
    )
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        version = u.get("document_versions", imported["version_id"])
        ref = u.get("file_refs", version["file_ref_id"])
        u.change(
            "file_refs",
            {"id": ref["id"]},
            filename="ledger.csv",
            media_type="text/csv",
        )
        current_company = u.get("companies", company["id"])
    granted = request(
        "alice",
        "PUT",
        f"/admin/companies/{company['id']}/grants",
        json={
            "expected_company_revision": current_company["revision"],
            "resource_kind": "document",
            "resource_id": imported["document_id"],
            "user_id": ids["bob"],
            "role": "reader",
            "active": True,
        },
    )
    assert granted.status_code == 200, granted.text
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        initialize(u, ids["bob"])
        registered = _register_template(
            u, company["id"], "declarative", runtime, ids["bob"]
        )
        COMMAND_KEY.set(f"issue261-library-{uuid4()}")
        started = start_workflow(
            u,
            ids["bob"],
            {
                "work_context": {
                    "kind": "company",
                    "company_id": company["id"],
                    "org_id": None,
                },
                "template_id": registered["template"]["id"],
                "input_modes": ["direct"],
                "source_ids": [],
            },
            {},
            {},
            runtime,
        )
        selection = select_input(
            u,
            ids["bob"],
            {
                "source_kind": "company_library",
                "company_document_version_id": imported["version_id"],
                "role_id": "ledger",
            },
            {"run_id": started["run"]["id"]},
            {},
            runtime,
        )
        assert selection["role_id"] == "ledger"


def test_flow_v2_양식응답은_입력역할을_공개_필드로_반환한다():
    from app.modules.settings.service import _template_response

    role = {
        "id": "ledger",
        "display_name": "원장",
        "guidance": "원장 자료를 선택하세요.",
        "formats": ["csv"],
        "columns": [],
        "key_columns": [],
        "time_column": None,
        "timezone": "UTC",
        "duplicate_policy": "reject",
        "required": True,
    }
    schema = {
        "title": "계산 양식",
        "definition_format": "flow_v2",
        "calculation_plan": {"mode": "declarative", "input_roles": [role]},
        "catalog_visibility": "official",
        "owner": {"kind": "public"},
        "authored_schema": {},
        "fields": [],
        "document_spec": {},
        "scope_schema": {},
    }

    response = _template_response(
        {
            "id": "template-id",
            "template_key": "declarative-template",
            "version": 1,
            "schema": schema,
        }
    )

    assert response["input_roles"] == [role]
    assert response["calculation_mode"] == "declarative"
    assert response["schema"] == {}
