"""회사와 개인 업무의 입력 모드별 시작 조건을 검증한다."""

from uuid import uuid4

import pytest

from app.core.exceptions import AppError
from app.modules.document import service as document
from app.modules.settings.service import initialize
from app.modules.workflow import service as workflow
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import create_ref, sha
from app.use_cases import input_flow
from app.use_cases.workflow_flow import start_workflow
from tests.test_company_workflows import (
    _create,
    _reassign_company_run,
    _set_company_member,
    _start_company_run,
)

pytest_plugins = ["tests.test_company_workflows", "tests.test_input_readiness"]


def test_회사_업무는_출처_없는_자동수집을_거부하고_직접_입력을_허용한다(company_case):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"회사 입력 모드 {uuid4()}")
    _set_company_member(request, runtime, company["id"], ids["bob"], True)

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        initialize(u, ids["bob"])
        template = u.add(
            "report_templates",
            template_key=f"company-input-mode-{uuid4()}",
            schema={"title": "회사 보고", "sections": ["summary"]},
            version=1,
            enabled=True,
        )

    body = {
        "work_context": {
            "kind": "company",
            "company_id": company["id"],
            "org_id": None,
        },
        "template_id": template["id"],
        "source_ids": [],
    }
    private_finalize = request(
        "bob",
        "POST",
        "/workflows",
        json={
            **body,
            "input_modes": ["direct"],
            "completion_policy": "private_finalize",
        },
    )
    assert private_finalize.status_code == 409

    unsupported = request(
        "bob", "POST", "/workflows", json={**body, "input_modes": ["automatic"]}
    )
    assert unsupported.status_code == 422

    supported = request(
        "bob", "POST", "/workflows", json={**body, "input_modes": ["direct"]}
    )
    assert supported.status_code == 201, supported.text
    assert supported.json()["data"]["run"]["input_modes"] == ["direct"]


@pytest.mark.parametrize(
    "modes",
    [
        ["direct"],
        ["recording"],
        ["automatic"],
        ["direct", "recording"],
        ["direct", "automatic"],
        ["recording", "automatic"],
        ["direct", "recording", "automatic"],
    ],
    ids=[
        "직접",
        "녹음",
        "자동수집",
        "직접-녹음",
        "직접-자동",
        "녹음-자동",
        "세가지병행",
    ],
)
def test_개인_업무는_입력모드를_단독_또는_병행해_시작하고_허용된_부분집합으로_변경한다(
    input_case, modes
):
    case = input_case
    actor = case["ids"]["author"]
    case["app"].command_key = f"input-mode-{uuid4()}"

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        workflow.end_run(u, actor, {}, {"run_id": case["run"]["id"]}, {}, case["app"])
        source_ids = []
        if "automatic" in modes:
            integration = u.one("integrations", user_id=actor, provider="google")
            device = u.add("devices", user_id=actor, last_seen_at=u.timestamp)
            drive = u.add(
                "sources",
                user_id=actor,
                kind="drive",
                purpose="input",
                integration_id=integration["id"],
                device_id=None,
                locator="fixture-drive-folder",
                status="active",
            )
            pc = u.add(
                "sources",
                user_id=actor,
                kind="pc",
                purpose="input",
                integration_id=None,
                device_id=device["id"],
                locator="fixture-pc-root",
                status="active",
            )
            source_ids = [drive["id"], pc["id"]]
        created = start_workflow(
            u,
            actor,
            {
                "template_id": case["ids"]["template"],
                "source_ids": source_ids,
                "input_modes": modes,
            },
            {},
            {},
            case["app"],
        )
        run = created["run"]
        item = u.add(
            "input_items",
            run_id=run["id"],
            input_key=f"selected-{uuid4()}",
            source_kind="direct",
            client_filename="fixture.txt",
            status="selected",
        )

        unsupported_mode = (
            next(
                mode
                for mode in ("direct", "recording", "automatic")
                if mode not in modes
            )
            if len(modes) < 3
            else "unsupported"
        )
        with pytest.raises(AppError) as error:
            document.close_selection(
                u,
                actor,
                {"input_modes": [unsupported_mode]},
                {"run_id": run["id"]},
                {},
                case["app"],
            )
        assert error.value.status == 422

        document.close_selection(
            u,
            actor,
            {"input_modes": [modes[0]]},
            {"run_id": run["id"]},
            {},
            case["app"],
        )
        saved = u.get("workflow_runs", run["id"])
        assert saved["settings_snapshot"]["input_modes"] == [modes[0]]
        assert u.get("input_items", item["id"])["status"] == "selected"
        assert saved["settings_snapshot"]["source_ids"] == source_ids


@pytest.mark.parametrize(
    "calculation_plan", [{}, {"mode": "none"}], ids=["mode-생략", "mode-none"]
)
def test_개인_flow_v2는_계산모드가_없거나_none이어도_direct만_허용한다(
    input_case, calculation_plan
):
    case = input_case
    actor = case["ids"]["author"]
    case["app"].command_key = f"flow-v2-{uuid4()}"

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        workflow.end_run(u, actor, {}, {"run_id": case["run"]["id"]}, {}, case["app"])
        template = u.add(
            "report_templates",
            template_key=f"personal-flow-{uuid4()}",
            schema={
                "title": "개인 flow",
                "definition_format": "flow_v2",
                "calculation_plan": calculation_plan,
                "scope_schema": {
                    "type": "object",
                    "properties": {},
                    "required": [],
                    "additionalProperties": False,
                },
            },
            version=1,
            enabled=True,
        )
        base = {
            "template_id": template["id"],
            "source_ids": [],
            "work_context": {"kind": "personal"},
            "completion_policy": "private_finalize",
        }
        with pytest.raises(AppError) as error:
            start_workflow(
                u, actor, {**base, "input_modes": ["recording"]}, {}, {}, case["app"]
            )
        assert error.value.status == 409

        created = start_workflow(
            u, actor, {**base, "input_modes": ["direct"]}, {}, {}, case["app"]
        )
        assert created["run"]["input_modes"] == ["direct"]
        input_flow.select_input(
            u,
            actor,
            {"source_kind": "direct", "client_filename": "flow.txt"},
            {"run_id": created["run"]["id"]},
            {},
            case["app"],
        )
        with pytest.raises(AppError) as change_error:
            input_flow.close_selection(
                u,
                actor,
                {"input_modes": ["recording"]},
                {"run_id": created["run"]["id"]},
                {},
                case["app"],
            )
        assert change_error.value.status == 422


def test_회사_업무는_입력변경과_재개에서도_direct만_유지한다(company_case):
    request, ids, runtime = company_case
    company, template, started = _start_company_run(request, ids, runtime)
    run_id = started["run"]["id"]

    selected = request(
        "bob",
        "POST",
        f"/runs/{run_id}/inputs",
        json={"source_kind": "direct", "client_filename": "company.txt"},
    )
    assert selected.status_code == 201, selected.json()
    changed = request(
        "bob",
        "POST",
        f"/runs/{run_id}/input-selection/complete",
        json={"input_modes": ["recording"]},
    )
    assert changed.status_code == 422
    unchanged = request(
        "bob",
        "POST",
        f"/runs/{run_id}/input-selection/complete",
        json={"input_modes": ["direct"]},
    )
    assert unchanged.status_code == 200, unchanged.json()

    _set_company_member(request, runtime, company["id"], ids["bob"], False)
    _reassign_company_run(request, runtime, company, started, ids["charlie"])
    blocked = request("charlie", "GET", f"/runs/{run_id}").json()["data"]
    resumed = request(
        "charlie",
        "POST",
        f"/runs/{run_id}/resume",
        json={
            "expected_state_version": blocked["state_version"],
            "expected_assignment_epoch": blocked["assignment_epoch"],
        },
    )
    assert resumed.status_code == 200, resumed.json()
    assert resumed.json()["data"]["input_modes"] == ["direct"]


def test_회사_flow_v2는_direct만_시작모드로_받는다(company_case):
    request, ids, runtime = company_case
    company = _create(request, ids["alice"], f"회사 flow {uuid4()}")
    _set_company_member(request, runtime, company["id"], ids["bob"], True)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        initialize(u, ids["bob"])
        template = u.add(
            "report_templates",
            template_key=f"company-flow-{uuid4()}",
            owner_id=None,
            owner_company_id=company["id"],
            owner_kind="company",
            schema={
                "title": "회사 flow",
                "definition_format": "flow_v2",
                "calculation_plan": {"mode": "none"},
                "scope_schema": {
                    "type": "object",
                    "properties": {},
                    "required": [],
                    "additionalProperties": False,
                },
            },
            version=1,
            enabled=True,
        )
        source_bytes = b"flow-v2 company template source"
        source_ref = create_ref(
            u,
            runtime.storage,
            ids["bob"],
            "report_template",
            template["id"],
            "source.pdf",
            "application/pdf",
            source_bytes,
            company_id=company["id"],
        )
        u.add(
            "report_template_assets",
            template_id=template["id"],
            asset_role="source",
            object_key=None,
            file_ref_id=source_ref["id"],
            filename="source.pdf",
            media_type="application/pdf",
            sha256=sha(source_bytes),
            size_bytes=len(source_bytes),
            asset_key="source",
        )

    base = {
        "template_id": template["id"],
        "source_ids": [],
        "work_context": {
            "kind": "company",
            "company_id": company["id"],
            "org_id": None,
        },
    }
    rejected = request(
        "bob", "POST", "/workflows", json={**base, "input_modes": ["automatic"]}
    )
    assert rejected.status_code == 422
    accepted = request(
        "bob", "POST", "/workflows", json={**base, "input_modes": ["direct"]}
    )
    assert accepted.status_code == 201, accepted.json()
    started = accepted.json()["data"]
    assert started["run"]["input_modes"] == ["direct"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        input_flow.select_input(
            u,
            ids["bob"],
            {"source_kind": "direct", "client_filename": "flow.txt"},
            {"run_id": started["run"]["id"]},
            {},
            runtime,
        )
        with pytest.raises(AppError) as error:
            input_flow.close_selection(
                u,
                ids["bob"],
                {"input_modes": ["automatic"]},
                {"run_id": started["run"]["id"]},
                {},
                runtime,
            )
        assert error.value.status == 422
        input_flow.close_selection(
            u,
            ids["bob"],
            {"input_modes": ["direct"]},
            {"run_id": started["run"]["id"]},
            {},
            runtime,
        )

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        current = u.get("workflow_runs", started["run"]["id"])
        workflow.release(u, ids["bob"], current["id"])
        u.change(
            "workflow_runs",
            {"id": current["id"]},
            status="blocked",
            blocked_stage="assignee_unavailable",
            resume_status="collecting",
            resume_blocked_stage=None,
            resume_slot_held=False,
            state_version=current["state_version"] + 1,
        )
    blocked = request("bob", "GET", f"/runs/{started['run']['id']}").json()["data"]
    resumed = request(
        "bob",
        "POST",
        f"/runs/{started['run']['id']}/resume",
        json={
            "expected_state_version": blocked["state_version"],
            "expected_assignment_epoch": blocked["assignment_epoch"],
        },
    )
    assert resumed.status_code == 200, resumed.json()
    assert resumed.json()["data"]["input_modes"] == ["direct"]

    assert started["run"]["input_modes"] == ["direct"]


def test_서로_다른_수동_업무는_동시에_열고_독립적으로_종료한다(input_case):
    case = input_case
    actor = case["ids"]["author"]
    app = case["app"]
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        runs = []
        for mode in ("direct", "recording"):
            app.command_key = str(uuid4())
            result = start_workflow(
                u,
                actor,
                {
                    "template_id": case["ids"]["template"],
                    "source_ids": [],
                    "input_modes": [mode],
                },
                {},
                {},
                app,
            )
            runs.append(result["run"])
        for run in runs:
            row = workflow.workflow_by_id(u, run["workflow_id"])
            assert workflow.workflow_dto(u, row)["active_run_id"] == run["id"]
        workflow.end_run(u, actor, {}, {"run_id": runs[1]["id"]}, {}, app)
        assert workflow.active_slot_for_run(u, actor, runs[0]["id"])
        assert not workflow.active_slot_for_run(u, actor, runs[1]["id"])
        assert workflow.active_run_for_owner(u, actor)["id"] == runs[0]["id"]


def test_recording_selection_is_atomic(input_case):
    case = input_case
    run_id = case["run"]["id"]
    actor = case["ids"]["author"]
    path = {"run_id": run_id}
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        run = u.get("workflow_runs", run_id)
        u.change(
            "workflow_runs",
            {"id": run_id},
            settings_snapshot={
                **run["settings_snapshot"],
                "input_modes": ["recording"],
            },
        )
        ids = []
        for status in ("failed", "valid", "valid"):
            rec = u.add(
                "recordings",
                run_id=run_id,
                owner_id=actor,
                mode="meeting",
                codec="opus",
                container="webm",
                status="ready",
                duration_ms=1000,
                missing_ranges=[],
            )
            document.add_recording_input(u, run_id, rec["id"])
            item = u.one("input_items", recording_id=rec["id"])
            ids.append(item["id"])
            if status == "failed":
                document.fail_input(u, item["id"], "RESULT_UNKNOWN")
            else:
                transcript = u.add(
                    "transcripts",
                    recording_id=rec["id"],
                    status="ready",
                    model_id="test-model",
                    codec_info={},
                    segments=[],
                )
                document.complete_recording_input(u, rec["id"], transcript["id"])

    def close(u, excluded):
        body = {"input_modes": ["recording"], "excluded_recording_input_ids": excluded}
        document.close_selection(u, actor, body, path, {}, case["app"])

    for invalid in (ids, [ids[0], str(uuid4())]):
        with pytest.raises(AppError), case["engine"].begin() as connection:
            close(UnitOfWork(connection), invalid)
    with (
        pytest.raises(RuntimeError, match="rollback"),
        case["engine"].begin() as connection,
    ):
        close(UnitOfWork(connection), ids[:2])
        raise RuntimeError("rollback")
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("workflow_runs", run_id)["input_selection_closed_at"] is None
        assert [u.get("input_items", key)["status"] for key in ids] == [
            "failed",
            "valid",
            "valid",
        ]
        close(u, ids[:2])
        assert [u.get("input_items", key)["status"] for key in ids] == [
            "excluded",
            "excluded",
            "valid",
        ]
        assert u.get("input_items", ids[0])["excluded_by"] == actor
        assert u.get("workflow_runs", run_id)["input_selection_closed_at"]


def test_batch_exclusions_apply_only_to_current_selectable_inputs(input_case):
    case = input_case
    run_id = case["run"]["id"]

    def close(u, ids, field="excluded_input_ids"):
        document.close_selection(
            u,
            case["ids"]["author"],
            {"input_modes": ["direct", "automatic"], field: ids},
            {"run_id": run_id},
            {},
            case["app"],
        )

    with case["engine"].begin() as conn:
        u = UnitOfWork(conn)
        run = u.get("workflow_runs", run_id)
        u.change(
            "workflow_runs",
            {"id": run_id},
            settings_snapshot={
                **run["settings_snapshot"],
                "input_modes": ["direct", "automatic"],
            },
        )
        ids = [
            u.add(
                "input_items",
                run_id=run_id,
                input_key=kind,
                source_kind=kind,
                external_id=None if kind == "direct" else f"{kind}-ref",
                status="failed",
                client_filename=kind + ".txt",
            )["id"]
            for kind in ("direct", "drive", "pc")
        ]
        pending = u.add(
            "input_items",
            run_id=run_id,
            input_key="busy",
            source_kind="direct",
            status="acquiring",
            client_filename="busy.pdf",
        )
        for blocked in (pending["id"], str(uuid4())):
            with pytest.raises(AppError):
                close(u, [ids[0], blocked])
        with pytest.raises(AppError):
            close(u, ids[:1], "excluded_recording_input_ids")
        assert u.get("input_items", ids[0])["status"] == "failed"
    with pytest.raises(RuntimeError, match="rollback"), case["engine"].begin() as conn:
        close(UnitOfWork(conn), ids)
        raise RuntimeError("rollback")
    with case["engine"].begin() as conn:
        u = UnitOfWork(conn)
        assert u.get("workflow_runs", run_id)["input_selection_closed_at"] is None
        assert all(u.get("input_items", key)["status"] == "failed" for key in ids)
        close(u, ids)
        assert all(u.get("input_items", key)["status"] == "excluded" for key in ids)
        assert u.get("input_items", pending["id"])["status"] == "acquiring"
