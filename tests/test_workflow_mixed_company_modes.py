"""Q5 workflow input-mode snapshots and role mappings."""

from datetime import timedelta
from uuid import uuid4

import pytest

from app.core.contracts import SCHEMAS, validate
from app.core.exceptions import AppError
from app.core.surface import ApiSurface
from app.modules import document
from app.modules.auth.service import csrf
from app.modules.classification import initialize_policy
from app.modules.workflow import automatic_role_mappings_for_source
from app.modules.workflow import service as workflow
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import create_ref
from app.use_cases.input_flow import (
    assign_unique_automatic_input_roles,
    close_selection,
    run_dto,
    try_generation,
)
from scripts.seed import seed

pytest_plugins = ["tests.test_input_readiness", "tests.test_api_anonymous_contract"]


def _add_role_to_seed_template(u: UnitOfWork, template_id: str) -> dict:
    template = u.get("report_templates", template_id)
    schema = {
        **template["schema"],
        "input_roles": [
            {"id": "ledger", "required": True, "formats": ["csv"]},
            {"id": "payroll", "required": True, "formats": ["csv"]},
        ],
    }
    u.change("report_templates", {"id": template_id}, schema=schema)
    return u.get("report_templates", template_id)


def _set_readiness_roles(u: UnitOfWork, template_id: str) -> None:
    template = u.get("report_templates", template_id)
    schema = {
        **template["schema"],
        "definition_format": "flow_v2",
        "calculation_plan": {
            "mode": "declarative",
            "input_roles": [
                {"id": "ledger", "required": True, "formats": ["csv"]},
                {"id": "notes", "required": False, "formats": ["csv"]},
            ],
        },
    }
    u.change("report_templates", {"id": template_id}, schema=schema)


def _add_csv_input(
    u: UnitOfWork,
    case: dict,
    run_id: str,
    key: str,
    *,
    role_id: str | None = None,
    content: bytes = b"key,value\n1,2\n",
    source_id: str | None = None,
    source_kind: str = "direct",
) -> dict:
    owner_id = case["ids"]["author"]
    document_id, version_id = str(uuid4()), str(uuid4())
    doc = u.add(
        "documents",
        id=document_id,
        owner_id=owner_id,
        source_id=None,
        external_id=None,
        title=f"{key}.csv",
        latest_version_id=None,
        tracked=False,
        expires_at=u.timestamp + timedelta(days=90),
    )
    ref = create_ref(
        u,
        case["storage"],
        owner_id,
        "source",
        version_id,
        f"{key}.csv",
        "text/csv",
        content,
    )
    version = u.add(
        "document_versions",
        id=version_id,
        owner_id=owner_id,
        document_id=doc["id"],
        version_no=1,
        parent_version_id=None,
        file_ref_id=ref["id"],
        extraction_version="v2",
        extracted_text="key value 1 2",
        extraction_metadata={},
    )
    u.change("documents", {"id": doc["id"]}, latest_version_id=version["id"])
    initialize_policy(u, "document", doc["id"], "L1", owner_id)
    return u.add(
        "input_items",
        run_id=run_id,
        input_key=key,
        source_kind=source_kind,
        source_id=source_id,
        external_id=key if source_kind in {"drive", "pc"} else None,
        client_filename=f"{key}.csv",
        status="valid",
        document_version_id=version["id"],
        role_id=role_id,
    )


def _start_mapped_collection(
    case: dict, mappings: list[dict], *, source_id: str | None = None
) -> dict:
    actor = case["ids"]["author"]
    app = case["runtime"]
    source_id = source_id or case["drive_source"]["id"]
    app.command_key = f"q5-role-collection-{uuid4()}"
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        workflow.end_run(u, actor, {}, {"run_id": case["run"]["id"]}, {}, app)
        template = _add_role_to_seed_template(u, case["ids"]["template"])
        created = workflow.start(
            u,
            actor,
            {
                "template_id": template["id"],
                "input_modes": ["automatic"],
                "source_ids": [source_id],
                "role_mappings": mappings,
            },
            {},
            {},
            app,
        )
        return {"template": template, **created}


def test_필수역할누락은_생성을막고_보완후선택사항없이_실행한다(input_case):
    case = input_case
    run_id = case["run"]["id"]
    actor = case["ids"]["author"]
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        _set_readiness_roles(u, case["ids"]["template"])
        item = _add_csv_input(u, case, run_id, "ledger-file")
        u.add(
            "input_items",
            run_id=run_id,
            input_key="optional-failed",
            source_kind="direct",
            client_filename="optional.csv",
            status="failed",
            role_id="notes",
        )
        u.add(
            "input_items",
            run_id=run_id,
            input_key="optional-excluded",
            source_kind="direct",
            client_filename="excluded.csv",
            status="excluded",
            excluded_at=u.timestamp,
            excluded_by=actor,
            role_id="notes",
        )
        run = u.get("workflow_runs", run_id)
        u.change(
            "workflow_runs",
            {"id": run_id},
            settings_snapshot={
                **run["settings_snapshot"],
                "input_modes": ["direct", "automatic"],
            },
        )

        response = close_selection(
            u,
            actor,
            {"input_modes": ["direct", "automatic"]},
            {"run_id": run_id},
            {},
            case["app"],
        )

        run = u.get("workflow_runs", run_id)
        assert run["generation_input_snapshot"] is None
        assert run["status"] == "blocked"
        assert run["blocked_stage"] == "input_collection"
        assert not u.rows("jobs", run_id=run_id, kind="generate_report")
        assert not response["input_ready"]

        u.change("input_items", {"id": item["id"]}, role_id="ledger")
        workflow.reopen_selection(u, run_id)
        corrected = close_selection(
            u,
            actor,
            {"input_modes": ["direct", "automatic"]},
            {"run_id": run_id},
            {},
            case["app"],
        )

        run = u.get("workflow_runs", run_id)
        assert run["generation_input_snapshot"] is not None
        assert len(u.rows("jobs", run_id=run_id, kind="generate_report")) == 1
        assert corrected["input_ready"]


def test_필수역할의_미검증복수입력은_생성을막는다(input_case):
    case = input_case
    run_id = case["run"]["id"]
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        _set_readiness_roles(u, case["ids"]["template"])
        for key in ("ledger-one", "ledger-two"):
            item = _add_csv_input(u, case, run_id, key)
            u.change("input_items", {"id": item["id"]}, role_id="ledger")
        workflow.close_input_selection(
            u, u.get("workflow_runs", run_id), ["direct"], pending=False
        )

        try_generation(u, run_id, case["app"])

        run = u.get("workflow_runs", run_id)
        assert run["generation_input_snapshot"] is None
        assert run["status"] == "blocked"
        assert run["blocked_stage"] == "input_collection"
        assert not u.rows("jobs", run_id=run_id, kind="generate_report")


def test_동시에_준비판정을해도_생성작업은_한건만등록된다(input_case):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    case = input_case
    run_id = case["run"]["id"]
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        _set_readiness_roles(u, case["ids"]["template"])
        item = _add_csv_input(u, case, run_id, "ledger-file")
        u.change("input_items", {"id": item["id"]}, role_id="ledger")
        workflow.close_input_selection(
            u, u.get("workflow_runs", run_id), ["direct"], pending=False
        )

    barrier = Barrier(2)

    def complete_generation_readiness() -> None:
        barrier.wait(timeout=5)
        with case["engine"].begin() as connection:
            try_generation(UnitOfWork(connection), run_id, case["app"])

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(complete_generation_readiness) for _ in range(2)]
        for future in futures:
            future.result(timeout=15)

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        run = u.get("workflow_runs", run_id)
        jobs = u.rows("jobs", run_id=run_id, kind="generate_report")
        assert run["generation_input_snapshot"] is not None
        assert len(jobs) == 1


def test_자동수집_역할매핑은_검증후_실행설정에_고정된다(collection_case):
    case = collection_case
    actor = case["ids"]["author"]
    app = case["runtime"]
    app.command_key = f"q5-role-mapping-{uuid4()}"

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        workflow.end_run(u, actor, {}, {"run_id": case["run"]["id"]}, {}, app)
        template = _add_role_to_seed_template(u, case["ids"]["template"])
        mappings = [
            {
                "role_id": "ledger",
                "source_ids": [case["drive_source"]["id"]],
                "title_query": "ledger",
            }
        ]

        created = workflow.start(
            u,
            actor,
            {
                "template_id": template["id"],
                "input_modes": ["automatic", "direct"],
                "source_ids": [
                    case["drive_source"]["id"],
                    case["pc_source"]["id"],
                ],
                "role_mappings": mappings,
            },
            {},
            {},
            app,
        )

        assert created["run"]["settings_snapshot"]["role_mappings"] == mappings
        assert run_dto(u, created["run"], actor=actor)["role_mappings"] == mappings
        assert (
            automatic_role_mappings_for_source(
                created["run"], case["drive_source"]["id"]
            )
            == mappings
        )


def test_드라이브_역할검색은_고정된검색어를사용하고_불일치자료를등록하지않는다(
    collection_case,
):
    from app.workers.processing import finish_call, perform_call, prepare_call

    case = collection_case
    source_id = case["drive_source"]["id"]
    created = _start_mapped_collection(
        case,
        [
            {
                "role_id": "ledger",
                "source_ids": [source_id],
                "title_query": "ledger",
            }
        ],
    )
    case["runtime"].adapters.files = [
        {"id": "drive-ledger", "name": "ledger-2026.csv"},
        {"id": "drive-payroll", "name": "payroll-2026.csv"},
        {"id": "drive-ledger", "name": "ledger-2026.csv"},
    ]

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        job = next(
            job
            for job in workflow.run_jobs(u, created["run"]["id"])
            if job["kind"] == "collect_document" and job["input_ref"].get("discover")
        )
        prepared = prepare_call(u, job, case["runtime"])
        discovered = perform_call(job, prepared, case["runtime"])
        finish_call(u, job, case["runtime"], prepared, discovered)
        inputs = document.inputs_for_run(u, created["run"]["id"])

        assert case["runtime"].adapters.discover_queries == ["ledger"]
        assert [item["client_filename"] for item in inputs] == ["ledger-2026.csv"]
        assert inputs[0]["role_id"] is None


def test_pc_자동수집은_역할별검색어와형식으로목록을필터링한다(collection_case):
    from app.modules.workflow.pc import claim as claim_pc_command
    from app.use_cases.pc_flow import result as submit_pc_result

    case = collection_case
    source_id = case["pc_source"]["id"]
    created = _start_mapped_collection(
        case,
        [
            {
                "role_id": "ledger",
                "source_ids": [source_id],
                "title_query": "ledger",
            }
        ],
        source_id=source_id,
    )

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        command = next(
            command
            for command in workflow.pc_commands_for_owner(u, case["ids"]["author"])
            if command["source_id"] == source_id
            and command["action"] == "list"
            and command["job_id"]
            in {job["id"] for job in workflow.run_jobs(u, created["run"]["id"])}
        )
        claimed = claim_pc_command(
            u,
            case["ids"]["author"],
            {"device_id": case["device"]["id"]},
            {"command_id": command["id"]},
            {},
            case["runtime"],
        )
        submit_pc_result(
            u,
            case["ids"]["author"],
            {
                "device_id": case["device"]["id"],
                "claim_token": claimed["claim_token"],
                "outcome": "succeeded",
                "files": [
                    {
                        "relative_locator": "ledger-2026.csv",
                        "filename": "ledger-2026.csv",
                        "modified_at": (u.timestamp - timedelta(minutes=1)).isoformat(),
                    },
                    {
                        "relative_locator": "payroll-2026.csv",
                        "filename": "payroll-2026.csv",
                        "modified_at": (u.timestamp - timedelta(minutes=1)).isoformat(),
                    },
                    {
                        "relative_locator": "ledger-2026.pdf",
                        "filename": "ledger-2026.pdf",
                        "modified_at": (u.timestamp - timedelta(minutes=1)).isoformat(),
                    },
                ],
            },
            {"command_id": command["id"]},
            {},
            case["runtime"],
        )

        inputs = document.inputs_for_run(u, created["run"]["id"])
        read_commands = [
            item
            for item in workflow.pc_commands_for_owner(u, case["ids"]["author"])
            if item["job_id"]
            in {job["id"] for job in workflow.run_jobs(u, created["run"]["id"])}
            and item["action"] == "read"
        ]

        assert [item["client_filename"] for item in inputs] == ["ledger-2026.csv"]
        assert len(read_commands) == 1


def test_유일한_자동수집후보만_역할에_연결한다(collection_case):
    case = collection_case
    source_id = case["drive_source"]["id"]
    created = _start_mapped_collection(
        case,
        [
            {
                "role_id": "ledger",
                "source_ids": [source_id],
                "title_query": "ledger",
            }
        ],
    )

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        discovery = next(
            job
            for job in workflow.run_jobs(u, created["run"]["id"])
            if job["kind"] == "collect_document" and job["input_ref"].get("discover")
        )
        u.change("jobs", {"id": discovery["id"]}, status="succeeded")
        item = _add_csv_input(
            u,
            case,
            created["run"]["id"],
            "ledger-2026",
            source_id=source_id,
            source_kind="drive",
        )
        state_version = u.get("workflow_runs", created["run"]["id"])["state_version"]

        assigned = assign_unique_automatic_input_roles(u, created["run"])

        assert assigned == [item["id"]]
        assert u.get("input_items", item["id"])["role_id"] == "ledger"
        assert u.get("workflow_runs", created["run"]["id"])["state_version"] == (
            state_version + 1
        )
        assert not u.rows("jobs", run_id=created["run"]["id"], kind="generate_report")


def test_복수후보와복수역할에일치하는자료는_자동연결하지않는다(collection_case):
    case = collection_case
    source_id = case["drive_source"]["id"]
    created = _start_mapped_collection(
        case,
        [
            {
                "role_id": "ledger",
                "source_ids": [source_id],
                "title_query": "period",
            },
            {
                "role_id": "payroll",
                "source_ids": [source_id],
                "title_query": "period",
            },
        ],
    )

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        discovery = next(
            job
            for job in workflow.run_jobs(u, created["run"]["id"])
            if job["kind"] == "collect_document" and job["input_ref"].get("discover")
        )
        u.change("jobs", {"id": discovery["id"]}, status="succeeded")
        items = [
            _add_csv_input(
                u,
                case,
                created["run"]["id"],
                filename,
                source_id=source_id,
                source_kind="drive",
            )
            for filename in ("period-ledger", "period-payroll")
        ]

        assigned = assign_unique_automatic_input_roles(u, created["run"])

        assert assigned == []
        assert all(
            u.get("input_items", item["id"])["role_id"] is None for item in items
        )


def test_역할자동연결직전_출처권한철회를다시검사한다(collection_case):
    case = collection_case
    source_id = case["drive_source"]["id"]
    created = _start_mapped_collection(
        case,
        [
            {
                "role_id": "ledger",
                "source_ids": [source_id],
                "title_query": "ledger",
            }
        ],
    )

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        discovery = next(
            job
            for job in workflow.run_jobs(u, created["run"]["id"])
            if job["kind"] == "collect_document" and job["input_ref"].get("discover")
        )
        u.change("jobs", {"id": discovery["id"]}, status="succeeded")
        item = _add_csv_input(
            u,
            case,
            created["run"]["id"],
            "ledger-2026",
            source_id=source_id,
            source_kind="drive",
        )
        u.change("sources", {"id": source_id}, status="disconnected")

        assigned = assign_unique_automatic_input_roles(u, created["run"])

        assert assigned == []
        assert u.get("input_items", item["id"])["role_id"] is None


def test_역할자동연결직전_현재기밀열람권한을다시검사한다(collection_case):
    case = collection_case
    source_id = case["drive_source"]["id"]
    created = _start_mapped_collection(
        case,
        [
            {
                "role_id": "ledger",
                "source_ids": [source_id],
                "title_query": "ledger",
            }
        ],
    )

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        discovery = next(
            job
            for job in workflow.run_jobs(u, created["run"]["id"])
            if job["kind"] == "collect_document" and job["input_ref"].get("discover")
        )
        u.change("jobs", {"id": discovery["id"]}, status="succeeded")
        item = _add_csv_input(
            u,
            case,
            created["run"]["id"],
            "ledger-2026",
            source_id=source_id,
            source_kind="drive",
        )
        policy = u.one(
            "classification_policies",
            resource_type="document",
            resource_id=u.get("document_versions", item["document_version_id"])[
                "document_id"
            ],
        )
        u.change(
            "classification_policies",
            {"id": policy["id"]},
            classification="L3",
            owner_only_read=True,
            sole_viewer_user_id=case["ids"]["reviewer"],
            policy_version=policy["policy_version"] + 1,
        )

        assigned = assign_unique_automatic_input_roles(u, created["run"])

        assert assigned == []
        assert u.get("input_items", item["id"])["role_id"] is None


def test_하나의_출처를_서로다른_역할에_매핑할수_있다(collection_case):
    case = collection_case
    actor = case["ids"]["author"]
    app = case["runtime"]
    app.command_key = f"q5-shared-role-source-{uuid4()}"

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        workflow.end_run(u, actor, {}, {"run_id": case["run"]["id"]}, {}, app)
        template = _add_role_to_seed_template(u, case["ids"]["template"])
        source_id = case["drive_source"]["id"]
        mappings = [
            {"role_id": role_id, "source_ids": [source_id], "title_query": role_id}
            for role_id in ("ledger", "payroll")
        ]

        created = workflow.start(
            u,
            actor,
            {
                "template_id": template["id"],
                "input_modes": ["automatic", "direct"],
                "source_ids": [source_id],
                "role_mappings": mappings,
            },
            {},
            {},
            app,
        )

        assert created["run"]["settings_snapshot"]["role_mappings"] == mappings
        assert automatic_role_mappings_for_source(created["run"], source_id) == mappings


def test_예약_역할매핑은_검증후_기본설정에_고정된다(collection_case):
    case = collection_case
    actor = case["ids"]["author"]
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        _add_role_to_seed_template(u, case["ids"]["template"])
        mappings = [
            {
                "role_id": "ledger",
                "source_ids": [case["drive_source"]["id"]],
                "title_query": "ledger",
            }
        ]
        values = workflow.schedule_values(
            u,
            actor,
            {
                "frequency": "daily",
                "timezone": "Asia/Seoul",
                "period_rule": "last_7_days",
                "enabled": True,
                "local_time": "09:00",
                "defaults": {
                    "template_id": case["ids"]["template"],
                    "input_modes": ["automatic"],
                    "input_source_ids": [case["drive_source"]["id"]],
                    "role_mappings": mappings,
                },
            },
        )

        assert values["settings_ref"]["role_mappings"] == mappings


def test_시작_요청_계약은_역할매핑을_허용한다():
    validate(
        SCHEMAS["StartInput"],
        {
            "template_id": str(uuid4()),
            "input_modes": ["automatic", "direct"],
            "source_ids": [str(uuid4())],
            "role_mappings": [
                {
                    "role_id": "ledger",
                    "source_ids": [str(uuid4())],
                    "title_query": "ledger",
                }
            ],
        },
    )


@pytest.mark.parametrize(
    "mapping_update",
    [
        {"role_id": "unknown"},
        {"source_ids": ["not-selected"]},
        {"title_query": "x" * 201},
    ],
    ids=["역할없음", "선택하지않은출처", "검색어길이초과"],
)
def test_잘못된_자동수집_역할매핑은_실행을_만들지_않는다(
    collection_case, mapping_update
):
    case = collection_case
    actor = case["ids"]["author"]
    app = case["runtime"]
    app.command_key = f"q5-invalid-role-mapping-{uuid4()}"

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        workflow.end_run(u, actor, {}, {"run_id": case["run"]["id"]}, {}, app)
        template = _add_role_to_seed_template(u, case["ids"]["template"])
        mapping = {
            "role_id": "ledger",
            "source_ids": [case["drive_source"]["id"]],
            "title_query": "ledger",
            **mapping_update,
        }
        existing_workflows = len(u.rows("workflows"))

        with pytest.raises(AppError) as error:
            workflow.start(
                u,
                actor,
                {
                    "template_id": template["id"],
                    "input_modes": ["automatic", "direct"],
                    "source_ids": [case["drive_source"]["id"]],
                    "role_mappings": [mapping],
                },
                {},
                {},
                app,
            )

        assert error.value.status == 422
        assert len(u.rows("workflows")) == existing_workflows


def test_역할선택_HTTP는_최신권한과_상태버전을_검사하고_멱등재생한다(
    authenticated_clients,
):
    clients, sessions = authenticated_clients
    client = clients[ApiSurface.MEMBER]
    runtime = client.app.state.runtime
    ids = seed(runtime.engine)
    actor = ids["author"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        template = u.get("report_templates", ids["template"])
        schema = {
            **template["schema"],
            "input_roles": [_validation_role()],
        }
        u.change("report_templates", {"id": template["id"]}, schema=schema)
        created = workflow.start(
            u,
            actor,
            {
                "template_id": template["id"],
                "input_modes": ["direct"],
                "source_ids": [],
            },
            {},
            {},
            runtime,
        )
        run = created["run"]
        candidate = _add_csv_input(
            u,
            {"ids": ids, "storage": runtime.storage},
            run["id"],
            "candidate",
            role_id="previous-role",
        )
        candidate_ref_id = u.get("document_versions", candidate["document_version_id"])[
            "file_ref_id"
        ]
        state_version = 7
        u.change(
            "workflow_runs",
            {"id": run["id"]},
            status="blocked",
            blocked_stage="input_collection",
            input_selection_closed_at=u.timestamp,
            selection_finalized_at=u.timestamp,
            state_version=state_version,
        )
        run = u.get("workflow_runs", run["id"])

    token = sessions[ApiSurface.MEMBER]
    headers = {
        "Origin": runtime.config.origin,
        "X-CSRF-Token": csrf(runtime.config.session_secret, token),
        "Idempotency-Key": "role-selection-http-test",
    }
    path = f"/api/v1/runs/{run['id']}/inputs/role-selection"
    body = {
        "role_id": "ledger",
        "input_ids": [candidate["id"]],
        "expected_state_version": state_version,
    }
    first = client.patch(path, json=body, headers=headers)
    assert first.status_code == 200, first.json()
    result = first.json()["data"]
    assert result["selected_input_ids"] == [candidate["id"]]
    assert [item["id"] for item in result["changed_inputs"]] == [candidate["id"]]

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        changed_run = workflow.run_by_id(u, run["id"])
        assert changed_run["state_version"] == state_version + 1
        assert changed_run["status"] == "collecting"
        assert changed_run["blocked_stage"] is None
        assert changed_run["input_selection_closed_at"] is None
        assert changed_run["selection_finalized_at"] is None
        assert changed_run["generation_input_snapshot"] is None
        assert not workflow.run_jobs(u, run["id"])
        assert document.input_item_by_id(u, candidate["id"])["role_id"] == "ledger"

    replay = client.patch(path, json=body, headers=headers)
    assert replay.status_code == 200, replay.json()
    assert replay.json()["data"]["selected_input_ids"] == [candidate["id"]]
    assert replay.json()["data"]["changed_inputs"] == []

    stale = client.patch(
        path,
        json={**body, "expected_state_version": state_version},
        headers={**headers, "Idempotency-Key": "role-selection-stale-version"},
    )
    assert stale.status_code == 409, stale.json()
    assert stale.json()["error"]["code"] == "INVALID_STATE"
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert workflow.run_by_id(u, run["id"])["state_version"] == state_version + 1

    with runtime.engine.begin() as connection:
        UnitOfWork(connection).change(
            "file_refs", {"id": candidate_ref_id}, access_state="expired"
        )
    revoked_replay = client.patch(path, json=body, headers=headers)
    assert revoked_replay.status_code == 404, revoked_replay.json()


def test_열린_입력수집에서_서로다른_역할을_연속_지정할수_있다(authenticated_clients):
    clients, sessions = authenticated_clients
    client = clients[ApiSurface.MEMBER]
    runtime = client.app.state.runtime
    ids = seed(runtime.engine)
    actor = ids["author"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        template = u.get("report_templates", ids["template"])
        u.change(
            "report_templates",
            {"id": template["id"]},
            schema={
                **template["schema"],
                "input_roles": [
                    _validation_role(),
                    {**_validation_role(), "id": "payroll"},
                ],
            },
        )
        template = u.get("report_templates", ids["template"])
        created = workflow.start(
            u,
            actor,
            {
                "template_id": template["id"],
                "input_modes": ["direct"],
                "source_ids": [],
            },
            {},
            {},
            runtime,
        )
        run_id = created["run"]["id"]
        inputs = [
            _add_csv_input(
                u,
                {"ids": ids, "storage": runtime.storage},
                run_id,
                key,
            )
            for key in ("ledger-file", "payroll-file")
        ]
        run = workflow.run_by_id(u, run_id)
        assert run["status"] == "collecting"
        assert run["input_selection_closed_at"] is None
        assert run["selection_finalized_at"] is None
        expected_version = run["state_version"]

    token = sessions[ApiSurface.MEMBER]
    headers = {
        "Origin": runtime.config.origin,
        "X-CSRF-Token": csrf(runtime.config.session_secret, token),
    }
    path = f"/api/v1/runs/{run_id}/inputs/role-selection"
    first = client.patch(
        path,
        json={
            "role_id": "ledger",
            "input_ids": [inputs[0]["id"]],
            "expected_state_version": expected_version,
        },
        headers={**headers, "Idempotency-Key": "open-role-selection-ledger"},
    )
    assert first.status_code == 200, first.json()

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        run = workflow.run_by_id(u, run_id)
        assert run["state_version"] == expected_version + 1
        assert run["status"] == "collecting"
        assert run["input_selection_closed_at"] is None
        assert run["selection_finalized_at"] is None
        second_version = run["state_version"]

    second = client.patch(
        path,
        json={
            "role_id": "payroll",
            "input_ids": [inputs[1]["id"]],
            "expected_state_version": second_version,
        },
        headers={**headers, "Idempotency-Key": "open-role-selection-payroll"},
    )
    assert second.status_code == 200, second.json()
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        run = workflow.run_by_id(u, run_id)
        assert run["state_version"] == expected_version + 2
        assert run["status"] == "collecting"
        assert run["input_selection_closed_at"] is None
        assert run["selection_finalized_at"] is None
        assert run["generation_input_snapshot"] is None
        assert not workflow.run_jobs(u, run_id)
        assert document.input_item_by_id(u, inputs[0]["id"])["role_id"] == "ledger"
        assert document.input_item_by_id(u, inputs[1]["id"])["role_id"] == "payroll"


def _validation_role(*, required_column: str = "value") -> dict:
    columns = [
        {"name": "key", "type": "string", "nullable": False, "unit": "id"},
        {
            "name": required_column,
            "type": "integer",
            "nullable": False,
            "unit": "count",
        },
    ]
    return {
        "id": "ledger",
        "required": True,
        "formats": ["csv"],
        "columns": columns,
        "key_columns": ["key"],
        "time_column": None,
        "timezone": "UTC",
        "duplicate_policy": "reject",
    }


def _role_selection_fixture(runtime, ids):
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        template = u.get("report_templates", ids["template"])
        u.change(
            "report_templates",
            {"id": template["id"]},
            schema={
                **template["schema"],
                "input_roles": [_validation_role()],
            },
        )
        run = workflow.start(
            u,
            ids["author"],
            {
                "template_id": template["id"],
                "input_modes": ["direct"],
                "source_ids": [],
            },
            {},
            {},
            runtime,
        )["run"]
        candidate = _add_csv_input(
            u,
            {"ids": ids, "storage": runtime.storage},
            run["id"],
            "validated-ledger",
        )
        ref_id = u.get("document_versions", candidate["document_version_id"])[
            "file_ref_id"
        ]
        return run["id"], candidate["id"], ref_id


def _role_selection_headers(runtime, token: str, key: str) -> dict:
    return {
        "Origin": runtime.config.origin,
        "X-CSRF-Token": csrf(runtime.config.session_secret, token),
        "Idempotency-Key": key,
    }


def test_역할선택은_실제_열과_키가_유효한_파일만_저장한다(authenticated_clients):
    clients, sessions = authenticated_clients
    client = clients[ApiSurface.MEMBER]
    runtime = client.app.state.runtime
    ids = seed(runtime.engine)
    run_id, input_id, _ = _role_selection_fixture(runtime, ids)
    body = {
        "role_id": "ledger",
        "input_ids": [input_id],
        "expected_state_version": 1,
    }
    response = client.patch(
        f"/api/v1/runs/{run_id}/inputs/role-selection",
        json=body,
        headers=_role_selection_headers(
            runtime, sessions[ApiSurface.MEMBER], "role-selection-valid-content"
        ),
    )
    assert response.status_code == 200, response.json()
    assert response.json()["data"]["selected_input_ids"] == [input_id]


def test_역할선택은_필수열누락을_거부하고_기존상태를_보존한다(authenticated_clients):
    clients, sessions = authenticated_clients
    client = clients[ApiSurface.MEMBER]
    runtime = client.app.state.runtime
    ids = seed(runtime.engine)
    run_id, input_id, _ = _role_selection_fixture(runtime, ids)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        template = u.get("report_templates", ids["template"])
        schema = {
            **template["schema"],
            "input_roles": [_validation_role(required_column="amount")],
        }
        u.change("report_templates", {"id": template["id"]}, schema=schema)
    body = {
        "role_id": "ledger",
        "input_ids": [input_id],
        "expected_state_version": 1,
    }
    response = client.patch(
        f"/api/v1/runs/{run_id}/inputs/role-selection",
        json=body,
        headers=_role_selection_headers(
            runtime, sessions[ApiSurface.MEMBER], "role-selection-invalid-columns"
        ),
    )
    assert response.status_code == 422, response.json()
    assert response.json()["error"]["code"] == "INVALID_CONTENT"
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert workflow.run_by_id(u, run_id)["state_version"] == 1
        assert document.input_item_by_id(u, input_id)["role_id"] is None


def test_역할선택은_업무키열누락을_거부한다(authenticated_clients):
    clients, sessions = authenticated_clients
    client = clients[ApiSurface.MEMBER]
    runtime = client.app.state.runtime
    ids = seed(runtime.engine)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        template = u.get("report_templates", ids["template"])
        u.change(
            "report_templates",
            {"id": template["id"]},
            schema={**template["schema"], "input_roles": [_validation_role()]},
        )
        run = workflow.start(
            u,
            ids["author"],
            {
                "template_id": template["id"],
                "input_modes": ["direct"],
                "source_ids": [],
            },
            {},
            {},
            runtime,
        )["run"]
        candidate = _add_csv_input(
            u,
            {"ids": ids, "storage": runtime.storage},
            run["id"],
            "missing-key-column",
            content=b"value\n2\n",
        )
    response = client.patch(
        f"/api/v1/runs/{run['id']}/inputs/role-selection",
        json={
            "role_id": "ledger",
            "input_ids": [candidate["id"]],
            "expected_state_version": run["state_version"],
        },
        headers=_role_selection_headers(
            runtime,
            sessions[ApiSurface.MEMBER],
            "role-selection-missing-business-key",
        ),
    )
    assert response.status_code == 422, response.json()
    assert response.json()["error"]["code"] == "INVALID_CONTENT"


@pytest.mark.parametrize("change", ["state_version", "revoke_access"])
def test_역할선택은_검증중_상태나_권한이_바뀌면_적용하지_않는다(
    authenticated_clients, monkeypatch, change
):
    clients, sessions = authenticated_clients
    client = clients[ApiSurface.MEMBER]
    runtime = client.app.state.runtime
    ids = seed(runtime.engine)
    run_id, input_id, ref_id = _role_selection_fixture(runtime, ids)
    original_read = runtime.storage.read

    def read_then_change_access(key: str) -> bytes:
        content = original_read(key)
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            if change == "state_version":
                run = workflow.run_by_id(u, run_id)
                u.change(
                    "workflow_runs",
                    {"id": run_id},
                    state_version=run["state_version"] + 1,
                )
            else:
                u.change("file_refs", {"id": ref_id}, access_state="expired")
        return content

    monkeypatch.setattr(runtime.storage, "read", read_then_change_access)
    response = client.patch(
        f"/api/v1/runs/{run_id}/inputs/role-selection",
        json={
            "role_id": "ledger",
            "input_ids": [input_id],
            "expected_state_version": 1,
        },
        headers=_role_selection_headers(
            runtime, sessions[ApiSurface.MEMBER], f"role-selection-race-{change}"
        ),
    )
    assert response.status_code == (409 if change == "state_version" else 404), (
        response.json()
    )
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert document.input_item_by_id(u, input_id)["role_id"] is None
