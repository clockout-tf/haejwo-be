"""회사 PC 자동 수집의 실제 HTTP 명령 경로와 현재 권한을 검증한다."""

import json
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.bootstrap import COMMAND_KEY
from app.core.config import CompanyAIBudget
from app.core.surface import ApiSurface
from app.main import create_app
from app.modules.auth.service import csrf, issue_session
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


def _start_company_pc_run(
    company_case, *, classification_default="L1", actor_key="alice"
):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"회사 PC 수집 {uuid4()}")
    actor = ids[actor_key]
    if actor_key != "alice":
        _set_company_member(request, runtime, company["id"], actor, True)
    with runtime.engine.begin() as connection:
        company_revision = UnitOfWork(connection).get("companies", company["id"])[
            "revision"
        ]
    team_response = request(
        "alice",
        "POST",
        f"/admin/companies/{company['id']}/teams",
        json={
            "expected_company_revision": company_revision,
            "initial_admin_id": ids["alice"],
            "name": "PC 수집 팀",
        },
    )
    assert team_response.status_code == 201, team_response.json()
    team_id = team_response.json()["data"]["id"]
    _set_company_team_member(request, runtime, company["id"], team_id, actor, True)

    device_id = str(uuid4())
    heartbeat = request(
        actor_key, "POST", "/devices/heartbeat", json={"device_id": device_id}
    )
    assert heartbeat.status_code == 200, heartbeat.json()
    source_response = request(
        actor_key,
        "POST",
        "/sources",
        json={
            "kind": "pc",
            "purpose": "input",
            "device_id": device_id,
            "locator": f"company-folder-{uuid4()}",
        },
    )
    assert source_response.status_code == 201, source_response.json()
    source_id = source_response.json()["data"]["id"]

    designated = request(
        actor_key,
        "POST",
        f"/companies/{company['id']}/pc-input-sources",
        json={
            "source_id": source_id,
            "display_alias": f"업무 PC {uuid4()}",
        },
    )
    assert designated.status_code == 201, designated.json()
    designation_id = designated.json()["data"]["designation_id"]

    if classification_default is not None:
        configured = request(
            "alice",
            "PUT",
            f"/companies/{company['id']}/pc-input-sources/{designation_id}/classification-default",
            json={
                "expected_policy_version": 1,
                "classification_default": classification_default,
            },
        )
        assert configured.status_code == 200, configured.json()

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        initialize(u, actor)
        registered = _register_template(u, company["id"], "declarative", runtime, actor)
        template = registered["template"]
        schema = json.loads(
            (
                Path(__file__).parent / "fixtures" / "reports" / "personal_fixture.json"
            ).read_text()
        )
        schema.update(
            template_key=template["template_key"],
            owner={"kind": "company", "company_id": company["id"]},
        )
        u.change("report_templates", {"id": template["id"]}, schema=schema)
        template["schema"] = schema
        COMMAND_KEY.set(f"company-pc-api-{uuid4()}")
        now = u.timestamp
        created = start_workflow(
            u,
            actor,
            {
                "work_context": {"kind": "team", "org_id": team_id},
                "template_id": template["id"],
                "input_modes": ["automatic"],
                "source_ids": [source_id],
                "role_mappings": [
                    {
                        "role_id": "tasks",
                        "source_ids": [source_id],
                        "title_query": "tasks",
                    }
                ],
                "scope_values": registered["scope"],
                "period_start": (now - timedelta(days=30)).isoformat(),
                "period_end": (now + timedelta(days=1)).isoformat(),
            },
            {},
            {},
            runtime,
        )

    runtime.config.ai_company_budgets[company["id"]] = CompanyAIBudget(
        daily_limit_microusd=1_000_000,
        monthly_limit_microusd=10_000_000,
    )
    runtime.config.ai_daily_cost_limit_microusd = 1_000_000
    runtime.config.ai_monthly_cost_limit_microusd = 10_000_000
    runtime.config.ai_context_limit = 100_000
    runtime.config.ai_input_price_microusd_per_million = 1_000
    runtime.config.ai_output_price_microusd_per_million = 1_000
    return {
        "request": request,
        "ids": ids,
        "actor_id": actor,
        "runtime": runtime,
        "company": company,
        "team_id": team_id,
        "device_id": device_id,
        "source_id": source_id,
        "designation_id": designation_id,
        **created,
    }


def _pc_client(case):
    runtime = case["runtime"]
    config = runtime.config.model_copy(deep=True)
    client_context = TestClient(create_app(config))
    return client_context, config


def _session(runtime, actor):
    with runtime.engine.begin() as connection:
        return issue_session(UnitOfWork(connection), actor, surface=ApiSurface.MEMBER)


def _request(client, config, token, actor, method, path, **kwargs):
    headers = {
        "Origin": config.origin,
        "X-CSRF-Token": csrf(config.session_secret, token),
        "X-Haejwo-User": actor,
        "Idempotency-Key": str(uuid4()),
    }
    headers.update(kwargs.pop("headers", {}))
    client.cookies.set(config.session_cookie_name, token)
    return client.request(method, "/api/v1" + path, headers=headers, **kwargs)


def _assert_company_input_file_access_boundaries(case, client, config, file_ref_id):
    request, runtime = case["request"], case["runtime"]
    ids = case["ids"]
    _set_company_member(request, runtime, case["company"]["id"], ids["charlie"], True)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        company = u.get("companies", case["company"]["id"])
    other_team = request(
        "alice",
        "POST",
        f"/admin/companies/{case['company']['id']}/teams",
        json={
            "expected_company_revision": company["revision"],
            "initial_admin_id": ids["alice"],
            "name": "다른 PC 입력 팀",
        },
    )
    assert other_team.status_code == 201, other_team.json()
    _set_company_team_member(
        request,
        runtime,
        case["company"]["id"],
        other_team.json()["data"]["id"],
        ids["charlie"],
        True,
    )
    _create(request, ids["operator"], f"별도 회사 {uuid4()}")

    for outsider_key in ("charlie", "operator"):
        outsider = ids[outsider_key]
        response = _request(
            client,
            config,
            _session(runtime, outsider),
            outsider,
            "GET",
            f"/files/{file_ref_id}",
        )
        assert response.status_code == 404, response.json()

    actor = case["actor_id"]
    _set_company_team_member(
        request,
        runtime,
        case["company"]["id"],
        case["team_id"],
        actor,
        False,
    )
    revoked = _request(
        client,
        config,
        _session(runtime, actor),
        actor,
        "GET",
        f"/files/{file_ref_id}",
    )
    assert revoked.status_code == 404, revoked.json()


def test_회사관리자는_회사에_속하지않은사용자의_PC출처_기본등급을_설정하지못한다(
    company_case,
):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"PC 출처 경계 {uuid4()}")
    device_id = str(uuid4())
    heartbeat = request(
        "charlie", "POST", "/devices/heartbeat", json={"device_id": device_id}
    )
    assert heartbeat.status_code == 200, heartbeat.json()
    source = request(
        "charlie",
        "POST",
        "/sources",
        json={
            "kind": "pc",
            "purpose": "input",
            "device_id": device_id,
            "locator": f"unaffiliated-source-{uuid4()}",
        },
    )
    assert source.status_code == 201, source.json()
    source_id = source.json()["data"]["id"]

    denied = request(
        "alice",
        "PUT",
        f"/sources/{source_id}/classification-defaults/company/{company['id']}",
        json={"expected_policy_version": 1, "classification_default": "L1"},
    )
    assert denied.status_code == 404
    assert denied.json()["error"]["code"] == "RESOURCE_NOT_FOUND"
    with runtime.engine.begin() as connection:
        assert not UnitOfWork(connection).rows(
            "classification_source_defaults", source_id=source_id
        )


def test_회사PC출처_본인만지정하고_응답에서_원본식별정보를_숨긴다(company_case):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"PC 지정 경계 {uuid4()}")
    _set_company_member(request, runtime, company["id"], ids["bob"], True)
    device_id = str(uuid4())
    assert (
        request(
            "bob", "POST", "/devices/heartbeat", json={"device_id": device_id}
        ).status_code
        == 200
    )
    source_response = request(
        "bob",
        "POST",
        "/sources",
        json={
            "kind": "pc",
            "purpose": "input",
            "device_id": device_id,
            "locator": f"private-path-{uuid4()}",
        },
    )
    assert source_response.status_code == 201, source_response.json()
    source_id = source_response.json()["data"]["id"]
    path = f"/companies/{company['id']}/pc-input-sources"

    legacy_default = request(
        "alice",
        "PUT",
        f"/sources/{source_id}/classification-defaults/company/{company['id']}",
        json={"expected_policy_version": 1, "classification_default": "L1"},
    )
    assert legacy_default.status_code == 403
    assert legacy_default.json()["error"]["code"] == "CLASSIFICATION_DENIED"

    admin_designation = request(
        "alice",
        "POST",
        path,
        json={"source_id": source_id, "display_alias": "팀 공유 PC"},
    )
    assert admin_designation.status_code == 404

    designated = request(
        "bob",
        "POST",
        path,
        json={"source_id": source_id, "display_alias": "팀 공유 PC"},
    )
    assert designated.status_code == 201, designated.json()
    data = designated.json()["data"]
    assert data["display_alias"] == "팀 공유 PC"
    assert data["designation_status"] == "active"
    assert data["classification_default"] is None
    assert set(data) == {
        "designation_id",
        "display_alias",
        "designation_status",
        "availability",
        "classification_default",
        "designation_version",
        "classification_policy_version",
    }
    assert source_id not in designated.text
    assert device_id not in designated.text
    assert "private-path" not in designated.text

    own_path = f"{path}?owner_only=true"
    assert request("alice", "GET", own_path).json()["data"]["items"] == []
    assert request("bob", "GET", own_path).json()["data"]["items"] == [data]
    assert request("alice", "GET", f"{path}?owner_only=false").json()["data"][
        "items"
    ] == [data]
    assert request("alice", "GET", f"{path}?owner_only=bad").status_code == 422

    listed = request("alice", "GET", path)
    assert listed.status_code == 200, listed.json()
    assert listed.json()["data"]["items"] == [data]

    outsider = request("charlie", "GET", path)
    assert outsider.status_code == 404


def test_현재배정팀원은_회사PC지정정보만조회하고_다른사람의_PC를_수집하지못한다(
    company_case,
):
    case = _start_company_pc_run(
        company_case, actor_key="bob", classification_default="L1"
    )
    request, runtime = case["request"], case["runtime"]
    company_id = case["company"]["id"]
    workflow_id = case["workflow"]["id"]
    run_id = case["run"]["id"]
    ids = case["ids"]
    _set_company_member(request, runtime, company_id, ids["charlie"], True)
    _set_company_team_member(
        request, runtime, company_id, case["team_id"], ids["charlie"], True
    )

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        run = u.get("workflow_runs", run_id)
        u.change(
            "workflow_runs",
            {"id": run_id},
            status="blocked",
            blocked_stage="assignee_unavailable",
            state_version=run["state_version"] + 1,
        )
        company_revision = u.get("companies", company_id)["revision"]
        expected_state_version = u.get("workflow_runs", run_id)["state_version"]

    reassigned = request(
        "alice",
        "POST",
        f"/admin/companies/{company_id}/workflows/{workflow_id}/reassign",
        json={
            "expected_company_revision": company_revision,
            "expected_state_version": expected_state_version,
            "assignee_user_id": ids["charlie"],
        },
    )
    assert reassigned.status_code == 200, reassigned.json()

    sources_path = f"/companies/{company_id}/pc-input-sources"
    listed = request("charlie", "GET", sources_path)
    assert listed.status_code == 200, listed.json()
    [designation] = listed.json()["data"]["items"]
    assert designation["designation_id"] == case["designation_id"]
    assert case["source_id"] not in listed.text
    assert ids["bob"] not in listed.text

    default_path = f"{sources_path}/{case['designation_id']}/classification-default"
    current_default = request("charlie", "GET", default_path)
    assert current_default.status_code == 200, current_default.json()
    assert current_default.json()["data"]["classification_default"] == "L1"

    change_default = request(
        "charlie",
        "PUT",
        default_path,
        json={"expected_policy_version": 2, "classification_default": "L2"},
    )
    assert change_default.status_code == 403
    assert change_default.json()["error"]["code"] == "ACCESS_DENIED"

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        command = u.one("pc_commands", owner_id=ids["bob"], source_id=case["source_id"])
        run = u.get("workflow_runs", run_id)
        assert run["settings_snapshot"]["source_ids"] == [case["source_id"]]
        assert run["settings_snapshot"]["role_mappings"][0]["source_ids"] == [
            case["source_id"]
        ]
        assert "designation_id" not in run["settings_snapshot"]

    claim = request(
        "charlie",
        "POST",
        f"/pc-commands/{command['id']}/claim",
        json={"device_id": case["device_id"]},
    )
    assert claim.status_code == 404
    assert claim.json()["error"]["code"] == "RESOURCE_NOT_FOUND"


def test_회사_PC기밀기본값은_관리자만_변경하고_버전과_기존API를_보호한다(
    company_case,
):
    case = _start_company_pc_run(
        company_case, actor_key="bob", classification_default=None
    )
    request, runtime = case["request"], case["runtime"]
    company_id = case["company"]["id"]
    designation_id = case["designation_id"]
    path = (
        f"/companies/{company_id}/pc-input-sources/"
        f"{designation_id}/classification-default"
    )

    current = request("bob", "GET", path)
    assert current.status_code == 200, current.json()
    assert current.json()["data"]["classification_default"] is None
    assert current.json()["data"]["classification_policy_version"] == 1

    owner_write = request(
        "bob",
        "PUT",
        path,
        json={"expected_policy_version": 1, "classification_default": "L1"},
    )
    assert owner_write.status_code == 403

    changed = request(
        "alice",
        "PUT",
        path,
        json={"expected_policy_version": 1, "classification_default": "L1"},
    )
    assert changed.status_code == 200, changed.json()
    assert changed.json()["data"]["classification_policy_version"] == 2

    no_op = request(
        "alice",
        "PUT",
        path,
        json={"expected_policy_version": 2, "classification_default": "L1"},
    )
    assert no_op.status_code == 200, no_op.json()
    assert no_op.json()["data"]["classification_policy_version"] == 2

    stale = request(
        "alice",
        "PUT",
        path,
        json={"expected_policy_version": 1, "classification_default": "L2"},
    )
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "CLASSIFICATION_CONFLICT"

    legacy = request(
        "alice",
        "PUT",
        f"/sources/{case['source_id']}/classification-defaults/company/{company_id}",
        json={"expected_policy_version": 1, "classification_default": "L2"},
    )
    assert legacy.status_code == 403
    assert legacy.json()["error"]["code"] == "CLASSIFICATION_DENIED"
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert not u.rows("classification_source_defaults", source_id=case["source_id"])


def test_회사PC출처_소유자가_회사관리자를_겸하면_기본등급을_변경한다(company_case):
    case = _start_company_pc_run(company_case, classification_default=None)
    request = case["request"]
    path = (
        f"/companies/{case['company']['id']}/pc-input-sources/"
        f"{case['designation_id']}/classification-default"
    )
    response = request(
        "alice",
        "PUT",
        path,
        json={"expected_policy_version": 1, "classification_default": "L2"},
    )
    assert response.status_code == 200, response.json()
    assert response.json()["data"]["classification_default"] == "L2"
    assert response.json()["data"]["classification_policy_version"] == 2


def test_회사PC지정은_버전으로_철회하고_재지정시_명시적으로_복구한다(company_case):
    case = _start_company_pc_run(
        company_case, actor_key="bob", classification_default=None
    )
    request = case["request"]
    company_id = case["company"]["id"]
    designation_id = case["designation_id"]
    path = f"/companies/{company_id}/pc-input-sources/{designation_id}/revoke"

    revoked = request(
        "bob",
        "POST",
        path,
        json={"expected_designation_version": 1},
    )
    assert revoked.status_code == 200, revoked.json()
    assert revoked.json()["data"]["designation_status"] == "revoked"
    assert revoked.json()["data"]["designation_version"] == 2

    stale = request(
        "bob",
        "POST",
        path,
        json={"expected_designation_version": 1},
    )
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "CLASSIFICATION_CONFLICT"

    reactivated = request(
        "bob",
        "POST",
        f"/companies/{company_id}/pc-input-sources",
        json={
            "source_id": case["source_id"],
            "display_alias": "다시 지정한 업무 PC",
        },
    )
    assert reactivated.status_code == 201, reactivated.json()
    assert reactivated.json()["data"]["designation_id"] == designation_id
    assert reactivated.json()["data"]["designation_status"] == "active"
    assert reactivated.json()["data"]["designation_version"] == 3


def test_회사멤버십철회가_PC지정을철회하고_이미발급한명령결과를차단한다(
    company_case,
):
    case = _start_company_pc_run(
        company_case, actor_key="bob", classification_default="L1"
    )
    request, runtime = case["request"], case["runtime"]
    actor, device_id = case["actor_id"], case["device_id"]
    token = _session(runtime, actor)
    client_context, config = _pc_client(case)

    with client_context as client:
        client.app.state.runtime.config.app_env = "production"
        commands = _request(
            client,
            config,
            token,
            actor,
            "GET",
            f"/devices/{device_id}/commands",
        )
        assert commands.status_code == 200, commands.json()
        [command] = commands.json()["data"]["items"]
        claimed = _request(
            client,
            config,
            token,
            actor,
            "POST",
            f"/pc-commands/{command['id']}/claim",
            json={"device_id": device_id},
        )
        assert claimed.status_code == 200, claimed.json()

        _set_company_member(request, runtime, case["company"]["id"], actor, False)
        result = _request(
            client,
            config,
            token,
            actor,
            "POST",
            f"/pc-commands/{command['id']}/result",
            json={
                "device_id": device_id,
                "claim_token": claimed.json()["data"]["claim_token"],
                "outcome": "succeeded",
                "files": [],
            },
        )
        assert result.status_code == 404, result.json()

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        designation = u.get(
            "company_pc_input_source_designations", case["designation_id"]
        )
        assert designation["status"] == "revoked"
        assert designation["designation_version"] == 2
        assert u.rows("input_items", run_id=case["run"]["id"]) == []

    _set_company_member(request, runtime, case["company"]["id"], actor, True)
    with runtime.engine.begin() as connection:
        designation = UnitOfWork(connection).get(
            "company_pc_input_source_designations", case["designation_id"]
        )
        assert designation["status"] == "revoked"

    redesignated = request(
        "bob",
        "POST",
        f"/companies/{case['company']['id']}/pc-input-sources",
        json={
            "source_id": case["source_id"],
            "display_alias": "명시적으로 재지정한 PC",
        },
    )
    assert redesignated.status_code == 201, redesignated.json()
    assert redesignated.json()["data"]["designation_id"] == case["designation_id"]
    assert redesignated.json()["data"]["designation_version"] == 3


def test_철회후재지정되어도_기존회사PC명령의claim을_막는다(company_case):
    case = _start_company_pc_run(company_case, actor_key="alice")
    runtime, actor = case["runtime"], case["actor_id"]
    token = _session(runtime, actor)
    client_context, config = _pc_client(case)

    with client_context as client:
        client.app.state.runtime.config.app_env = "production"
        listed = _request(
            client,
            config,
            token,
            actor,
            "GET",
            f"/devices/{case['device_id']}/commands",
        )
        assert listed.status_code == 200, listed.json()
        [command] = listed.json()["data"]["items"]

        revoked = case["request"](
            "alice",
            "POST",
            f"/companies/{case['company']['id']}/pc-input-sources/"
            f"{case['designation_id']}/revoke",
            json={"expected_designation_version": 1},
        )
        assert revoked.status_code == 200, revoked.json()

        redesignated = case["request"](
            "alice",
            "POST",
            f"/companies/{case['company']['id']}/pc-input-sources",
            json={
                "source_id": case["source_id"],
                "display_alias": "재지정된 PC",
            },
        )
        assert redesignated.status_code == 201, redesignated.json()
        assert redesignated.json()["data"]["designation_version"] == 3

        claim = _request(
            client,
            config,
            token,
            actor,
            "POST",
            f"/pc-commands/{command['id']}/claim",
            json={"device_id": case["device_id"]},
        )
        assert claim.status_code == 404, claim.json()

    with runtime.engine.begin() as connection:
        command_row = UnitOfWork(connection).get("pc_commands", command["id"])
        assert command_row["status"] == "pending"


def test_회사PC명령생성후_기밀기본값이변경되면claim을_막는다(company_case):
    case = _start_company_pc_run(
        company_case, actor_key="alice", classification_default="L1"
    )
    runtime, actor = case["runtime"], case["actor_id"]
    token = _session(runtime, actor)
    client_context, config = _pc_client(case)

    with client_context as client:
        client.app.state.runtime.config.app_env = "production"
        listed = _request(
            client,
            config,
            token,
            actor,
            "GET",
            f"/devices/{case['device_id']}/commands",
        )
        assert listed.status_code == 200, listed.json()
        [command] = listed.json()["data"]["items"]

        default_path = (
            f"/companies/{case['company']['id']}/pc-input-sources/"
            f"{case['designation_id']}/classification-default"
        )
        changed = case["request"](
            "alice",
            "PUT",
            default_path,
            json={"expected_policy_version": 2, "classification_default": "L2"},
        )
        assert changed.status_code == 200, changed.json()
        assert changed.json()["data"]["classification_policy_version"] == 3

        claim = _request(
            client,
            config,
            token,
            actor,
            "POST",
            f"/pc-commands/{command['id']}/claim",
            json={"device_id": case["device_id"]},
        )
        assert claim.status_code == 404, claim.json()

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.rows("input_items", run_id=case["run"]["id"]) == []
        assert u.rows("documents", source_id=case["source_id"]) == []
        assert (
            u.rows(
                "file_refs",
                owner_company_id=case["company"]["id"],
                kind="source",
            )
            == []
        )


def test_회사PC명령claim후_기밀기본값이변경되면결과저장을_막는다(company_case):
    case = _start_company_pc_run(
        company_case, actor_key="alice", classification_default="L1"
    )
    runtime, actor = case["runtime"], case["actor_id"]
    token = _session(runtime, actor)
    client_context, config = _pc_client(case)

    with client_context as client:
        client.app.state.runtime.config.app_env = "production"
        from app.modules.document.extraction import txt_extract

        client.app.state.runtime.adapters.extract = lambda data, name, media: (
            txt_extract(data)
        )
        listed = _request(
            client,
            config,
            token,
            actor,
            "GET",
            f"/devices/{case['device_id']}/commands",
        )
        assert listed.status_code == 200, listed.json()
        [list_command] = listed.json()["data"]["items"]
        claimed_list = _request(
            client,
            config,
            token,
            actor,
            "POST",
            f"/pc-commands/{list_command['id']}/claim",
            json={"device_id": case["device_id"]},
        )
        assert claimed_list.status_code == 200, claimed_list.json()
        modified_at = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        listed_result = _request(
            client,
            config,
            token,
            actor,
            "POST",
            f"/pc-commands/{list_command['id']}/result",
            json={
                "device_id": case["device_id"],
                "claim_token": claimed_list.json()["data"]["claim_token"],
                "outcome": "succeeded",
                "files": [
                    {
                        "relative_locator": "tasks.csv",
                        "filename": "tasks.csv",
                        "size_bytes": 20,
                        "modified_at": modified_at,
                    }
                ],
            },
        )
        assert listed_result.status_code == 200, listed_result.json()

        read_listing = _request(
            client,
            config,
            token,
            actor,
            "GET",
            f"/devices/{case['device_id']}/commands",
        )
        assert read_listing.status_code == 200, read_listing.json()
        [read_command] = read_listing.json()["data"]["items"]
        assert read_command["action"] == "read"
        claimed_read = _request(
            client,
            config,
            token,
            actor,
            "POST",
            f"/pc-commands/{read_command['id']}/claim",
            json={"device_id": case["device_id"]},
        )
        assert claimed_read.status_code == 200, claimed_read.json()
        content = b"task_id,state\nt1,completed\n"
        upload = _request(
            client,
            config,
            token,
            actor,
            "POST",
            "/uploads",
            json={
                "purpose": "pc_result",
                "target_id": read_command["id"],
                "filename": "tasks.csv",
                "media_type": "text/csv",
                "size_bytes": len(content),
            },
        )
        assert upload.status_code == 201, upload.json()
        upload_id = upload.json()["data"]["id"]
        staged = _request(
            client,
            config,
            token,
            actor,
            "PUT",
            f"/uploads/{upload_id}/content",
            content=content,
            headers={"Content-Type": "application/octet-stream"},
        )
        assert staged.status_code == 200, staged.json()

        default_path = (
            f"/companies/{case['company']['id']}/pc-input-sources/"
            f"{case['designation_id']}/classification-default"
        )
        changed = case["request"](
            "alice",
            "PUT",
            default_path,
            json={"expected_policy_version": 2, "classification_default": "L2"},
        )
        assert changed.status_code == 200, changed.json()

        stale_result = _request(
            client,
            config,
            token,
            actor,
            "POST",
            f"/pc-commands/{read_command['id']}/result",
            json={
                "device_id": case["device_id"],
                "claim_token": claimed_read.json()["data"]["claim_token"],
                "outcome": "succeeded",
                "upload_ids": [upload_id],
                "files": [
                    {
                        "relative_locator": "tasks.csv",
                        "filename": "tasks.csv",
                        "size_bytes": len(content),
                        "modified_at": modified_at,
                        "sha256": sha256(content).hexdigest(),
                    }
                ],
            },
        )
        assert stale_result.status_code == 404, stale_result.json()

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        [item] = u.rows("input_items", run_id=case["run"]["id"])
        assert item["status"] == "acquiring"
        assert item["document_version_id"] is None
        assert u.rows("documents", source_id=case["source_id"]) == []
        assert u.rows("document_versions", owner_company_id=case["company"]["id"]) == []
        assert (
            u.rows(
                "file_refs",
                owner_company_id=case["company"]["id"],
                kind="source",
            )
            == []
        )


def test_계정탈퇴확정은_PC출처지정을_같은트랜잭션에서_철회한다(company_case):
    from app.modules.lifecycle import deletion

    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"탈퇴 PC 출처 {uuid4()}")
    _set_company_member(request, runtime, company["id"], ids["bob"], True)
    device_id = str(uuid4())
    heartbeat = request(
        "bob", "POST", "/devices/heartbeat", json={"device_id": device_id}
    )
    assert heartbeat.status_code == 200, heartbeat.json()
    source = request(
        "bob",
        "POST",
        "/sources",
        json={
            "kind": "pc",
            "purpose": "input",
            "device_id": device_id,
            "locator": f"withdrawal-source-{uuid4()}",
        },
    )
    assert source.status_code == 201, source.json()
    source_id = source.json()["data"]["id"]
    designation = request(
        "bob",
        "POST",
        f"/companies/{company['id']}/pc-input-sources",
        json={"source_id": source_id, "display_alias": "탈퇴 테스트 PC"},
    )
    assert designation.status_code == 201, designation.json()
    designation_id = designation.json()["data"]["designation_id"]

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        preview = deletion.preview(
            u,
            ids["bob"],
            {"target_kind": "account", "target_id": ids["bob"], "scope": "account"},
            {},
            {},
            runtime,
        )
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        deletion.confirm(
            u,
            ids["bob"],
            {
                "confirmed": True,
                "remember_scope": False,
                "impact_digest": preview["impact_digest"],
            },
            {"deletion_id": preview["id"]},
            {},
            runtime,
        )
        assert u.get("users", ids["bob"])["status"] == "withdrawing"
        assert (
            u.get("company_pc_input_source_designations", designation_id)["status"]
            == "revoked"
        )


@pytest.mark.parametrize(
    ("actual_filename", "expected_role", "actor_key", "classification_default"),
    [
        ("tasks.csv", "tasks", "alice", "L1"),
        ("tasks-final.csv", "tasks", "alice", "L1"),
        ("unrelated.csv", None, "alice", "L1"),
        ("tasks.csv", "tasks", "bob", "L1"),
        ("tasks-final.csv", "tasks", "bob", "L1"),
        ("unrelated.csv", None, "bob", "L1"),
        ("tasks.csv", "tasks", "bob", None),
    ],
    ids=[
        "관리자-일치",
        "관리자-변경후일치",
        "관리자-변경후불일치",
        "일반팀원-일치",
        "일반팀원-변경후일치",
        "일반팀원-변경후불일치",
        "일반팀원-미확정자료",
    ],
)
def test_운영설정에서도_회사PC_목록읽기와_보고서생성까지_실행한다(
    company_case, actual_filename, expected_role, actor_key, classification_default
):
    case = _start_company_pc_run(
        company_case,
        actor_key=actor_key,
        classification_default=classification_default,
    )
    runtime, actor = case["runtime"], case["actor_id"]
    token = _session(runtime, actor)
    client_context, config = _pc_client(case)

    with client_context as client:
        if actor_key == "bob":
            denied_default_change = company_case[0](
                "bob",
                "PUT",
                f"/companies/{case['company']['id']}/pc-input-sources/{case['designation_id']}/classification-default",
                json={
                    "expected_policy_version": 2 if classification_default else 1,
                    "classification_default": "L3",
                },
            )
            assert denied_default_change.status_code == 403
            assert denied_default_change.json()["error"]["code"] == "ACCESS_DENIED"

        # TestAdapters는 유지하되 운영 환경 설정으로 좁은 회사 입력 예외를 검증한다.
        client.app.state.runtime.config.app_env = "production"
        from app.modules.document.extraction import txt_extract

        client.app.state.runtime.adapters.extract = lambda data, name, media: (
            txt_extract(data)
        )
        listed = _request(
            client,
            config,
            token,
            actor,
            "GET",
            f"/devices/{case['device_id']}/commands",
        )
        assert listed.status_code == 200, listed.json()
        [list_command] = listed.json()["data"]["items"]
        assert list_command["action"] == "list"
        local_time = datetime.now(timezone(timedelta(hours=9))).isoformat(
            timespec="seconds"
        )
        content = f"task_id,date,state\nt1,{local_time},completed\n".encode()

        claimed_list = _request(
            client,
            config,
            token,
            actor,
            "POST",
            f"/pc-commands/{list_command['id']}/claim",
            json={"device_id": case["device_id"]},
        )
        assert claimed_list.status_code == 200, claimed_list.json()
        claim_token = claimed_list.json()["data"]["claim_token"]
        modified_at = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        list_result = _request(
            client,
            config,
            token,
            actor,
            "POST",
            f"/pc-commands/{list_command['id']}/result",
            json={
                "device_id": case["device_id"],
                "claim_token": claim_token,
                "outcome": "succeeded",
                "files": [
                    {
                        "relative_locator": "tasks.csv",
                        "filename": "tasks.csv",
                        "size_bytes": len(content),
                        "modified_at": modified_at,
                    }
                ],
            },
        )
        assert list_result.status_code == 200, list_result.json()

        listed_read = _request(
            client,
            config,
            token,
            actor,
            "GET",
            f"/devices/{case['device_id']}/commands",
        )
        assert listed_read.status_code == 200, listed_read.json()
        [read_command] = listed_read.json()["data"]["items"]
        assert read_command["action"] == "read"
        claimed_read = _request(
            client,
            config,
            token,
            actor,
            "POST",
            f"/pc-commands/{read_command['id']}/claim",
            json={"device_id": case["device_id"]},
        )
        assert claimed_read.status_code == 200, claimed_read.json()
        claim_token = claimed_read.json()["data"]["claim_token"]

        upload = _request(
            client,
            config,
            token,
            actor,
            "POST",
            "/uploads",
            json={
                "purpose": "pc_result",
                "target_id": read_command["id"],
                "filename": actual_filename,
                "media_type": "text/csv",
                "size_bytes": len(content),
            },
        )
        assert upload.status_code == 201, upload.json()
        upload_id = upload.json()["data"]["id"]
        staged = _request(
            client,
            config,
            token,
            actor,
            "PUT",
            f"/uploads/{upload_id}/content",
            content=content,
            headers={"Content-Type": "application/octet-stream"},
        )
        assert staged.status_code == 200, staged.json()
        read_result = _request(
            client,
            config,
            token,
            actor,
            "POST",
            f"/pc-commands/{read_command['id']}/result",
            json={
                "device_id": case["device_id"],
                "claim_token": claim_token,
                "outcome": "succeeded",
                "upload_ids": [upload_id],
                "files": [
                    {
                        "relative_locator": "tasks.csv",
                        "filename": actual_filename,
                        "size_bytes": len(content),
                        "modified_at": modified_at,
                        "sha256": sha256(content).hexdigest(),
                    }
                ],
            },
        )
        assert read_result.status_code == 200, read_result.json()

        input_listing = _request(
            client,
            config,
            token,
            actor,
            "GET",
            f"/runs/{case['run']['id']}/inputs",
        )
        assert input_listing.status_code == 200, input_listing.json()
        [visible_input] = input_listing.json()["data"]["items"]
        assert visible_input["classification"]["current_classification"] == (
            classification_default or "L2"
        )
        assert visible_input["classification"]["confirmation_state"] == (
            "confirmed" if classification_default else "unconfirmed"
        )

        if classification_default is None:
            with runtime.engine.begin() as connection:
                u = UnitOfWork(connection)
                version = u.get(
                    "document_versions", visible_input["document_version_id"]
                )
                document_id = version["document_id"]
            denied_document_change = _request(
                client,
                config,
                token,
                actor,
                "POST",
                f"/documents/{document_id}/classification/requests",
                json={
                    "target_classification": "L1",
                    "expected_policy_version": 1,
                    "reason": "일반 팀원의 권한 없는 등급 변경 시험",
                },
            )
            assert denied_document_change.status_code == 403
            assert denied_document_change.json()["error"]["code"] == "ACCESS_DENIED"

            blocked_generation = _request(
                client,
                config,
                token,
                actor,
                "POST",
                f"/runs/{case['run']['id']}/input-selection/complete",
                json={"input_modes": ["automatic"]},
            )
            assert blocked_generation.status_code == 403, blocked_generation.json()
            assert blocked_generation.json()["error"]["code"] == "AI_POLICY_BLOCKED"
            with runtime.engine.begin() as connection:
                u = UnitOfWork(connection)
                assert (
                    u.one("jobs", run_id=case["run"]["id"], kind="generate_report")
                    is None
                )
                assert u.one("reports", workflow_id=case["workflow"]["id"]) is None
            return

        completed = _request(
            client,
            config,
            token,
            actor,
            "POST",
            f"/runs/{case['run']['id']}/input-selection/complete",
            json={"input_modes": ["automatic"]},
        )
        assert completed.status_code == 200, completed.json()

        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            [item] = u.rows("input_items", run_id=case["run"]["id"])
            version = u.get("document_versions", item["document_version_id"])
            assert item["status"] == "valid"
            assert item["role_id"] == expected_role
            assert item["ownership_kind"] == "company"
            assert item["ownership_company_id"] == case["company"]["id"]
            assert version["owner_id"] is None
            assert version["owner_company_id"] == case["company"]["id"]
            generation = u.one("jobs", run_id=case["run"]["id"], kind="generate_report")
            assert (generation is not None) is (expected_role is not None)

        if expected_role is None:
            assert completed.json()["data"]["input_ready"] is False
            return

        from app.platform.openai_report import OpenAIReportAdapter
        from tests.test_company_calculation_lifecycle_stub import StubbedReportAdapter

        app_runtime = client.app.state.runtime
        app_runtime.config.ai_adapter = "openai"
        app_runtime.config.openai_api_key = "stub-only-no-network"
        app_runtime.adapters.llm = OpenAIReportAdapter(app_runtime.config)
        stub = StubbedReportAdapter()
        stub.field_id = "analysis"
        app_runtime.adapters.llm._call = stub._call
        assert execute(client.app.state.runtime, generation["id"])
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            assert u.one("reports", workflow_id=case["workflow"]["id"])
            [item] = u.rows("input_items", run_id=case["run"]["id"])
            version = u.get("document_versions", item["document_version_id"])
            file_ref_id = version["file_ref_id"]
        if actor_key == "bob":
            _assert_company_input_file_access_boundaries(
                case, client, config, file_ref_id
            )


def test_팀_권한회수후_이미발급된_PC결과를_저장하지않는다(company_case):
    case = _start_company_pc_run(company_case)
    request, runtime = case["request"], case["runtime"]
    actor = case["ids"]["alice"]
    token = _session(runtime, actor)
    client_context, config = _pc_client(case)

    with client_context as client:
        client.app.state.runtime.config.app_env = "production"
        listed = _request(
            client,
            config,
            token,
            actor,
            "GET",
            f"/devices/{case['device_id']}/commands",
        )
        [list_command] = listed.json()["data"]["items"]
        claimed = _request(
            client,
            config,
            token,
            actor,
            "POST",
            f"/pc-commands/{list_command['id']}/claim",
            json={"device_id": case["device_id"]},
        )
        assert claimed.status_code == 200, claimed.json()
        _set_company_team_member(
            request,
            runtime,
            case["company"]["id"],
            case["team_id"],
            actor,
            False,
        )
        result = _request(
            client,
            config,
            token,
            actor,
            "POST",
            f"/pc-commands/{list_command['id']}/result",
            json={
                "device_id": case["device_id"],
                "claim_token": claimed.json()["data"]["claim_token"],
                "outcome": "succeeded",
                "files": [],
            },
        )
        assert result.status_code == 404, result.json()

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.rows("input_items", run_id=case["run"]["id"]) == []
        assert u.rows("documents", created_by=actor) == []


def test_회사PC가_오프라인이면_목록조회가_차단된다(company_case):
    case = _start_company_pc_run(company_case)
    runtime, actor = case["runtime"], case["ids"]["alice"]
    token = _session(runtime, actor)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        device = u.get("devices", case["device_id"])
        u.change(
            "devices",
            {"id": device["id"]},
            last_seen_at=u.timestamp - timedelta(minutes=2),
        )

    client_context, config = _pc_client(case)
    with client_context as client:
        client.app.state.runtime.config.app_env = "production"
        response = _request(
            client,
            config,
            token,
            actor,
            "GET",
            f"/devices/{case['device_id']}/commands",
        )
    assert response.status_code == 409, response.json()
    assert response.json()["error"]["code"] == "PC_OFFLINE"


def test_회사PC_결과자료는_출처의_L3_기밀등급을_상속한다(
    company_case,
):
    case = _start_company_pc_run(company_case, classification_default="L3")
    runtime, actor = case["runtime"], case["ids"]["alice"]
    token = _session(runtime, actor)
    client_context, config = _pc_client(case)
    modified_at = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    content = b"task_id,date,state\nt1,2026-12-19T15:00:00+09:00,completed\n"

    with client_context as client:
        client.app.state.runtime.config.app_env = "production"
        from app.modules.document.extraction import txt_extract

        client.app.state.runtime.adapters.extract = lambda data, name, media: (
            txt_extract(data)
        )
        listed = _request(
            client,
            config,
            token,
            actor,
            "GET",
            f"/devices/{case['device_id']}/commands",
        )
        [list_command] = listed.json()["data"]["items"]
        claimed_list = _request(
            client,
            config,
            token,
            actor,
            "POST",
            f"/pc-commands/{list_command['id']}/claim",
            json={"device_id": case["device_id"]},
        )
        listed_result = _request(
            client,
            config,
            token,
            actor,
            "POST",
            f"/pc-commands/{list_command['id']}/result",
            json={
                "device_id": case["device_id"],
                "claim_token": claimed_list.json()["data"]["claim_token"],
                "outcome": "succeeded",
                "files": [
                    {
                        "relative_locator": "tasks.csv",
                        "filename": "tasks.csv",
                        "size_bytes": len(content),
                        "modified_at": modified_at,
                    }
                ],
            },
        )
        assert listed_result.status_code == 200, listed_result.json()
        [read_command] = _request(
            client,
            config,
            token,
            actor,
            "GET",
            f"/devices/{case['device_id']}/commands",
        ).json()["data"]["items"]
        claimed_read = _request(
            client,
            config,
            token,
            actor,
            "POST",
            f"/pc-commands/{read_command['id']}/claim",
            json={"device_id": case["device_id"]},
        )
        upload = _request(
            client,
            config,
            token,
            actor,
            "POST",
            "/uploads",
            json={
                "purpose": "pc_result",
                "target_id": read_command["id"],
                "filename": "tasks.csv",
                "media_type": "text/csv",
                "size_bytes": len(content),
            },
        )
        upload_id = upload.json()["data"]["id"]
        staged = _request(
            client,
            config,
            token,
            actor,
            "PUT",
            f"/uploads/{upload_id}/content",
            content=content,
            headers={"Content-Type": "application/octet-stream"},
        )
        assert staged.status_code == 200, staged.json()
        saved = _request(
            client,
            config,
            token,
            actor,
            "POST",
            f"/pc-commands/{read_command['id']}/result",
            json={
                "device_id": case["device_id"],
                "claim_token": claimed_read.json()["data"]["claim_token"],
                "outcome": "succeeded",
                "upload_ids": [upload_id],
                "files": [
                    {
                        "relative_locator": "tasks.csv",
                        "filename": "tasks.csv",
                        "size_bytes": len(content),
                        "modified_at": modified_at,
                        "sha256": sha256(content).hexdigest(),
                    }
                ],
            },
        )

    assert saved.status_code == 200, saved.json()
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        [item] = u.rows("input_items", run_id=case["run"]["id"])
        assert item["status"] == "valid"
        assert item["ownership_kind"] == "company"
        version = u.get("document_versions", item["document_version_id"])
        policy = u.one(
            "classification_policies",
            resource_type="document",
            resource_id=version["document_id"],
        )
        assert policy["classification"] == "L3"
        assert policy["confirmation_state"] == "confirmed"


def test_회사PC의_중복후보는_역할연결과_생성을_보류한다(company_case):
    case = _start_company_pc_run(company_case)
    runtime, actor = case["runtime"], case["ids"]["alice"]
    token = _session(runtime, actor)
    client_context, config = _pc_client(case)
    modified_at = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    content = f"task_id,date,state\nt1,{datetime.now(timezone.utc).astimezone(timezone(timedelta(hours=9))).isoformat(timespec='seconds')},completed\n".encode()

    with client_context as client:
        client.app.state.runtime.config.app_env = "production"
        from app.modules.document.extraction import txt_extract

        client.app.state.runtime.adapters.extract = lambda data, name, media: (
            txt_extract(data)
        )
        listed = _request(
            client,
            config,
            token,
            actor,
            "GET",
            f"/devices/{case['device_id']}/commands",
        )
        [list_command] = listed.json()["data"]["items"]
        claim = _request(
            client,
            config,
            token,
            actor,
            "POST",
            f"/pc-commands/{list_command['id']}/claim",
            json={"device_id": case["device_id"]},
        )
        response = _request(
            client,
            config,
            token,
            actor,
            "POST",
            f"/pc-commands/{list_command['id']}/result",
            json={
                "device_id": case["device_id"],
                "claim_token": claim.json()["data"]["claim_token"],
                "outcome": "succeeded",
                "files": [
                    {
                        "relative_locator": name,
                        "filename": name,
                        "size_bytes": len(content),
                        "modified_at": modified_at,
                    }
                    for name in ("tasks.csv", "tasks-copy.csv")
                ],
            },
        )
        assert response.status_code == 200, response.json()
        read_commands = _request(
            client,
            config,
            token,
            actor,
            "GET",
            f"/devices/{case['device_id']}/commands",
        ).json()["data"]["items"]
        assert len(read_commands) == 2

        for command in read_commands:
            relative_locator = command["target"]["relative_locator"]
            filename = relative_locator.rsplit("/", 1)[-1]
            claimed = _request(
                client,
                config,
                token,
                actor,
                "POST",
                f"/pc-commands/{command['id']}/claim",
                json={"device_id": case["device_id"]},
            )
            assert claimed.status_code == 200, claimed.json()
            upload = _request(
                client,
                config,
                token,
                actor,
                "POST",
                "/uploads",
                json={
                    "purpose": "pc_result",
                    "target_id": command["id"],
                    "filename": filename,
                    "media_type": "text/csv",
                    "size_bytes": len(content),
                },
            )
            assert upload.status_code == 201, upload.json()
            upload_id = upload.json()["data"]["id"]
            staged = _request(
                client,
                config,
                token,
                actor,
                "PUT",
                f"/uploads/{upload_id}/content",
                content=content,
                headers={"Content-Type": "application/octet-stream"},
            )
            assert staged.status_code == 200, staged.json()
            result = _request(
                client,
                config,
                token,
                actor,
                "POST",
                f"/pc-commands/{command['id']}/result",
                json={
                    "device_id": case["device_id"],
                    "claim_token": claimed.json()["data"]["claim_token"],
                    "outcome": "succeeded",
                    "upload_ids": [upload_id],
                    "files": [
                        {
                            "relative_locator": relative_locator,
                            "filename": filename,
                            "size_bytes": len(content),
                            "modified_at": modified_at,
                            "sha256": sha256(content).hexdigest(),
                        }
                    ],
                },
            )
            assert result.status_code == 200, result.json()

        completed = _request(
            client,
            config,
            token,
            actor,
            "POST",
            f"/runs/{case['run']['id']}/input-selection/complete",
            json={"input_modes": ["automatic"]},
        )
        assert completed.status_code == 200, completed.json()
        assert completed.json()["data"]["input_ready"] is False

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        inputs = u.rows("input_items", run_id=case["run"]["id"])
        assert len(inputs) == 2
        assert {item["status"] for item in inputs} == {"valid"}
        assert {item["role_id"] for item in inputs} == {None}
        assert u.one("jobs", run_id=case["run"]["id"], kind="generate_report") is None


def test_revoked_company_pc_designation_blocks_scheduled_collection(company_case):
    from app.core.exceptions import AppError
    from app.modules.workflow.service import _validate_company_schedule

    case = _start_company_pc_run(company_case)
    request = case["request"]
    company_id = case["company"]["id"]
    response = request(
        "alice",
        "POST",
        f"/companies/{company_id}/pc-input-sources/{case['designation_id']}/revoke",
        json={"expected_designation_version": 1},
    )
    assert response.status_code == 200, response.json()
    with case["runtime"].engine.begin() as connection:
        u = UnitOfWork(connection)
        run = u.get("workflow_runs", case["run"]["id"])
        defaults = {
            "template_id": run["template_id"],
            "input_modes": ["automatic"],
            "input_source_ids": [case["source_id"]],
            "role_mappings": [
                {
                    "role_id": "tasks",
                    "source_ids": [case["source_id"]],
                    "title_query": "tasks",
                }
            ],
            "work_context": {
                "kind": "company",
                "company_id": company_id,
                "org_id": None,
            },
            "completion_policy": "independent_review",
        }
        with pytest.raises(AppError) as error:
            _validate_company_schedule(u, case["actor_id"], defaults, case["runtime"])
        assert error.value.status == 404
