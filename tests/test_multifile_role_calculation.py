"""계산 역할의 파일 수 제한과 입력 증거·권한 검증을 확인한다."""

import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.contracts import digest
from app.core.exceptions import AppError
from app.modules.classification import initialize_policy
from app.modules.document import service as document
from app.modules.report.calculations import (
    PreparedInput,
    calculate,
    validate_role_dataset,
)
from app.modules.workflow import service as workflow
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import create_ref, ref_snapshot
from app.use_cases import input_flow, request_flow
from app.workers.processing import _calculation_sources, calculate_generation

pytest_plugins = ["tests.test_input_readiness"]

PLAN = json.loads(
    (
        Path(__file__).parent / "fixtures" / "reports" / "personal_fixture.json"
    ).read_text()
)["calculation_plan"]
START = datetime.fromisoformat("2025-02-01T00:00:00+09:00")
END = datetime.fromisoformat("2025-03-01T00:00:00+09:00")


def _plan(duplicate_policy: str) -> dict:
    return {
        **PLAN,
        "input_roles": [
            {**PLAN["input_roles"][0], "duplicate_policy": duplicate_policy}
        ],
    }


def _input(version_id: str, content: bytes) -> PreparedInput:
    return PreparedInput("tasks", version_id, "csv", content)


def _completion_rate(plan: dict, inputs: list[PreparedInput]) -> tuple[str, dict]:
    result = calculate(plan, inputs, START, END)
    fact = result.facts["completion_rate"]
    evidence = result.provenance[fact["evidence_ids"][0]]
    return fact["value"], evidence


def test_역할당_단일파일은_계산하고_SHA근거를_보존한다():
    content = (
        b"task_id,date,state\n"
        b"t1,2025-02-03T09:00:00+09:00,planned\n"
        b"t2,2025-02-04T09:00:00+09:00,completed\n"
    )

    rate, evidence = _completion_rate(_plan("reject"), [_input("version-1", content)])

    assert rate == "50"
    assert evidence["input_version_ids"] == ["version-1"]
    assert evidence["input_digest"] == digest(
        [("version-1", hashlib.sha256(content).hexdigest())]
    )


def test_같은_역할의_서로다른_파일은_계산을_거부한다():
    first = b"task_id,date,state\nt1,2025-02-03T09:00:00+09:00,planned\n"
    second = b"task_id,date,state\nt2,2025-02-04T09:00:00+09:00,completed\n"

    with pytest.raises(AppError) as error:
        _completion_rate(
            _plan("reject"), [_input("version-1", first), _input("version-2", second)]
        )

    assert error.value.status == 422
    assert error.value.info["code"] == "INVALID_CONTENT"


def test_같은_SHA의_다른_참조도_같은_역할이면_거부한다():
    content = (
        b"task_id,date,state\n"
        b"t1,2025-02-03T09:00:00+09:00,planned\n"
        b"t2,2025-02-04T09:00:00+09:00,completed\n"
    )

    with pytest.raises(AppError) as error:
        _completion_rate(
            _plan("reject"),
            [_input("version-a", content), _input("version-b", content)],
        )

    assert error.value.status == 422
    assert error.value.info["code"] == "INVALID_CONTENT"


def test_중복_사업키는_정책에따라_동일행만_제거한다():
    identical_rows = (
        b"task_id,date,state\n"
        b"t1,2025-02-03T09:00:00+09:00,planned\n"
        b"t1,2025-02-03T09:00:00+09:00,planned\n"
    )
    conflicting_rows = (
        b"task_id,date,state\n"
        b"t1,2025-02-03T09:00:00+09:00,planned\n"
        b"t1,2025-02-03T09:00:00+09:00,completed\n"
    )

    rate, evidence = _completion_rate(
        _plan("dedupe_identical"), [_input("version-a", identical_rows)]
    )
    assert rate == "0"
    assert evidence["input_version_ids"] == ["version-a"]
    assert evidence["input_digest"] == digest(
        [("version-a", hashlib.sha256(identical_rows).hexdigest())]
    )

    with pytest.raises(AppError) as error:
        _completion_rate(
            _plan("dedupe_identical"), [_input("version-a", conflicting_rows)]
        )
    assert error.value.status == 422


def test_사업키_없는_역할은_복수파일_결합을_거부한다():
    plan = _plan("reject")
    plan["input_roles"][0]["key_columns"] = []
    first = b"task_id,date,state\nt1,2025-02-03T09:00:00+09:00,planned\n"
    second = b"task_id,date,state\nt2,2025-02-04T09:00:00+09:00,completed\n"

    with pytest.raises(AppError) as error:
        calculate(
            plan,
            [_input("version-1", first), _input("version-2", second)],
            START,
            END,
        )
    assert error.value.status == 422


def test_명시적_병합규칙이_없는_domain_역할은_복수파일을_거부한다():
    role = PLAN["input_roles"][0]
    content = b"task_id,date,state\nt1,2025-02-03T09:00:00+09:00,planned\n"

    with pytest.raises(AppError) as error:
        validate_role_dataset(
            "domain",
            role,
            [
                _input("version-a", content),
                _input("version-b", content + b"\n"),
            ],
        )

    assert error.value.status == 422


def test_같은_SHA를_다른역할에서_사용해도_파일은_한번읽고_각근거를_보존한다():
    content = (
        b"task_id,date,state\n"
        b"t1,2025-02-03T09:00:00+09:00,planned\n"
        b"t2,2025-02-04T09:00:00+09:00,completed\n"
    )
    source_digest = hashlib.sha256(content).hexdigest()

    class MemoryStorage:
        def __init__(self):
            self.reads = 0

        def read(self, key: str) -> bytes:
            assert key == "same-object"
            self.reads += 1
            return content

    plan = _plan("reject")
    second_role = {**plan["input_roles"][0], "id": "tasks_copy"}
    plan["input_roles"] = [plan["input_roles"][0], second_role]
    plan["steps"] = [
        {
            **plan["steps"][0],
            "id": "all",
            "role_id": "tasks",
        },
        {
            **plan["steps"][0],
            "id": "copy_all",
            "role_id": "tasks_copy",
        },
        {
            "id": "task_count",
            "op": "aggregate",
            "input_id": "all",
            "function": "count_distinct",
            "column": "task_id",
            "group_by": [],
            "null_policy": "reject",
            "unit": "count",
        },
        {
            "id": "copy_count",
            "op": "aggregate",
            "input_id": "copy_all",
            "function": "count_distinct",
            "column": "task_id",
            "group_by": [],
            "null_policy": "reject",
            "unit": "count",
        },
    ]
    plan["outputs"] = {
        "task_count": "task_count",
        "copy_count": "copy_count",
    }
    snapshot = (
        "ref-id",
        "owner-id",
        "blob-id",
        "same-object",
        source_digest,
        len(content),
    )
    storage = MemoryStorage()
    result = calculate_generation(
        SimpleNamespace(storage=storage),
        {
            "template": {"calculation_plan": plan},
            "calculation": {
                "sources": [
                    {
                        "role_id": "tasks",
                        "version_id": "version-a",
                        "source_format": "csv",
                        "source_snapshot": snapshot,
                        "filename": "source.csv",
                    },
                    {
                        "role_id": "tasks_copy",
                        "version_id": "version-b",
                        "source_format": "csv",
                        "source_snapshot": snapshot,
                        "filename": "source.csv",
                    },
                ],
                "scope_values": {},
                "start": START,
                "end": END,
            },
        },
    )

    assert result is not None
    assert storage.reads == 1
    assert result.facts["task_count"]["value"] == 2
    assert result.facts["copy_count"]["value"] == 2
    task_evidence = result.provenance[result.facts["task_count"]["evidence_ids"][0]]
    copy_evidence = result.provenance[result.facts["copy_count"]["evidence_ids"][0]]
    assert task_evidence["input_version_ids"] == ["version-a"]
    assert copy_evidence["input_version_ids"] == ["version-b"]
    assert task_evidence["input_digest"] != copy_evidence["input_digest"]


def test_domain_규칙이_불명확한_교차역할_중복자료는_읽기전에_거부한다():
    class MemoryStorage:
        reads = 0

        def read(self, key: str) -> bytes:
            self.reads += 1
            return b"same bytes"

    storage = MemoryStorage()
    snapshot = ("ref", "owner", "blob", "same-object", "same-digest", 10)
    prepared = {
        "template": {"calculation_plan": {"mode": "domain"}},
        "calculation": {
            "sources": [
                {
                    "role_id": "primary",
                    "version_id": "version-a",
                    "source_format": "csv",
                    "source_snapshot": snapshot,
                },
                {
                    "role_id": "supplement",
                    "version_id": "version-b",
                    "source_format": "csv",
                    "source_snapshot": snapshot,
                },
            ]
        },
    }

    with pytest.raises(AppError) as error:
        calculate_generation(SimpleNamespace(storage=storage), prepared)

    assert error.value.status == 422
    assert storage.reads == 0


@pytest.mark.parametrize(
    ("operation", "left_key", "right_key", "unit"),
    [
        ("ratio_percent", "numerator_id", "denominator_id", "percent"),
        ("difference", "left_id", "right_id", "count"),
    ],
)
def test_역할이다르면_동일한_데이터를_산술식에_함께_사용할수없다(
    operation, left_key, right_key, unit
):
    plan = _plan("reject")
    second_role = {**plan["input_roles"][0], "id": "tasks_copy"}
    plan["input_roles"].append(second_role)
    plan["steps"] = [
        {
            "id": "tasks_all",
            "op": "select",
            "role_id": "tasks",
            "period": "report_period",
        },
        {
            "id": "copy_all",
            "op": "select",
            "role_id": "tasks_copy",
            "period": "report_period",
        },
        {
            "id": "tasks_count",
            "op": "aggregate",
            "input_id": "tasks_all",
            "function": "count_distinct",
            "column": "task_id",
            "group_by": [],
            "null_policy": "reject",
            "unit": "count",
        },
        {
            "id": "copy_count",
            "op": "aggregate",
            "input_id": "copy_all",
            "function": "count_distinct",
            "column": "task_id",
            "group_by": [],
            "null_policy": "reject",
            "unit": "count",
        },
        {
            "id": "combined_rate",
            "op": operation,
            left_key: "tasks_count",
            right_key: "copy_count",
            "unit": unit,
        },
    ]
    plan["outputs"] = {"combined_rate": "combined_rate"}
    content = b"task_id,date,state\nt1,2025-02-03T09:00:00+09:00,planned\n"

    with pytest.raises(AppError) as error:
        calculate(
            plan,
            [
                _input("version-a", content),
                PreparedInput("tasks_copy", "version-b", "csv", content),
            ],
            START,
            END,
        )

    assert error.value.status == 422


def test_동일한_SHA라도_각_입력참조의_권한을_별도로_확인한다(input_case):
    case = input_case
    run = case["run"]
    content = b"task_id,date,state\nt1,2025-02-03T09:00:00+09:00,planned\n"
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        inputs = [
            _role_file(u, case, run["id"], "first-same-content", content),
            _role_file(u, case, run["id"], "second-same-content", content),
        ]
        entries = []
        for item, role_id in zip(inputs, ("tasks", "tasks_copy"), strict=True):
            u.change("input_items", {"id": item["id"]}, role_id=role_id)
            version = document.version_by_id(u, item["document_version_id"])
            ref = u.get("file_refs", version["file_ref_id"])
            entries.append(
                {
                    "kind": "document",
                    "input_id": item["id"],
                    "version_id": version["id"],
                    "role_id": role_id,
                    "source_format": "csv",
                    "source_snapshot": list(ref_snapshot(u, ref)),
                }
            )

        authorized = _calculation_sources(u, run, entries)
        assert [entry["role_id"] for entry in authorized] == ["tasks", "tasks_copy"]
        assert (
            authorized[0]["source_snapshot"][4] == authorized[1]["source_snapshot"][4]
        )

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        u.change(
            "file_refs",
            {"id": entries[1]["source_snapshot"][0]},
            owner_id=case["ids"]["reviewer"],
        )
        with pytest.raises(AppError) as error:
            _calculation_sources(u, run, entries)

    assert error.value.status == 404
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        second_ref_id = entries[1]["source_snapshot"][0]
        u.change(
            "file_refs",
            {"id": second_ref_id},
            owner_id=case["ids"]["reviewer"],
        )
        with pytest.raises(AppError) as error:
            _calculation_sources(u, run, entries)

    assert error.value.status == 404


def test_검증후_권한이_회수되면_역할선택을_저장하지_않는다(input_case):
    case = input_case
    run = _start_role_run(case, {**PLAN["input_roles"][0], "required": True})
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        item = _role_file(
            u,
            case,
            run["id"],
            "revoked-during-verification",
            b"task_id,date,state\nt1,2025-02-03T09:00:00+09:00,planned\n",
        )
        version = document.version_by_id(u, item["document_version_id"])
        ref_id = version["file_ref_id"]

    actor = case["ids"]["author"]
    body = {
        "role_id": "tasks",
        "input_ids": [item["id"]],
        "expected_state_version": run["state_version"],
    }
    path = {"run_id": run["id"]}
    query = {}
    with case["engine"].begin() as connection:
        context = request_flow.verification_context(
            UnitOfWork(connection),
            "replaceInputRoleSelection",
            actor,
            body,
            path,
            query,
            case["app"],
        )
    prepared = request_flow.verify_request(
        case["app"], "replaceInputRoleSelection", actor, body, context
    )

    # 요청 검증과 저장 사이에 자료 접근 권한이 회수된 상황을 재현한다.
    with case["engine"].begin() as connection:
        UnitOfWork(connection).change(
            "file_refs", {"id": ref_id}, owner_id=case["ids"]["reviewer"]
        )
    with case["engine"].begin() as connection, pytest.raises(AppError) as error:
        request_flow.execute_prepared(
            UnitOfWork(connection),
            case["app"],
            "replaceInputRoleSelection",
            actor,
            body,
            path,
            query,
            input_flow.replace_input_role_selection,
            prepared,
        )

    assert error.value.status == 404
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        assert document.input_item_by_id(u, item["id"])["role_id"] is None
        stored_run = workflow.run_by_id(u, run["id"])
        assert stored_run["settings_snapshot"].get("_verified_role_inputs") is None


def _role_file(
    u: UnitOfWork, case: dict, run_id: str, key: str, content: bytes
) -> dict:
    owner_id = case["ids"]["author"]
    document_id, version_id = str(uuid4()), str(uuid4())
    row = u.add(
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
        document_id=row["id"],
        version_no=1,
        parent_version_id=None,
        file_ref_id=ref["id"],
        extraction_version="v2",
        extracted_text="structured input",
        extraction_metadata={},
    )
    u.change("documents", {"id": row["id"]}, latest_version_id=version["id"])
    initialize_policy(u, "document", row["id"], "L1", owner_id)
    return u.add(
        "input_items",
        run_id=run_id,
        input_key=key,
        source_kind="direct",
        client_filename=f"{key}.csv",
        status="valid",
        document_version_id=version["id"],
        role_id=None,
    )


def _start_role_run(case: dict, role: dict) -> dict:
    case["app"].storage = case["storage"]
    schema = json.loads(
        (
            Path(__file__).parent / "fixtures" / "reports" / "personal_fixture.json"
        ).read_text()
    )
    schema["input_roles"] = [role]
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        template = u.get("report_templates", case["ids"]["template"])
        template_schema = {**template["schema"], "input_roles": [role]}
        if template_schema.get("definition_format") == "flow_v2":
            template_schema["calculation_plan"] = schema
            template_schema.pop("input_roles", None)
        u.change("report_templates", {"id": template["id"]}, schema=template_schema)
    return case["run"]


def _assign_role_inputs(
    case: dict, run: dict, role_id: str, input_ids: list[str]
) -> dict:
    actor = case["ids"]["author"]
    body = {
        "role_id": role_id,
        "input_ids": input_ids,
        "expected_state_version": run["state_version"],
    }
    path = {"run_id": run["id"]}
    query = {}
    app = case["app"]
    with case["engine"].begin() as connection:
        context = request_flow.verification_context(
            UnitOfWork(connection),
            "replaceInputRoleSelection",
            actor,
            body,
            path,
            query,
            app,
        )
    prepared = request_flow.verify_request(
        app, "replaceInputRoleSelection", actor, body, context
    )
    with case["engine"].begin() as connection:
        handled, result = request_flow.execute_prepared(
            UnitOfWork(connection),
            app,
            "replaceInputRoleSelection",
            actor,
            body,
            path,
            query,
            input_flow.replace_input_role_selection,
            prepared,
        )
    assert handled
    return result


def test_역할선택_Patch는_고정키로_검증된_단일파일을_연결한다(input_case):
    case = input_case
    role = {**PLAN["input_roles"][0], "required": True}
    run = _start_role_run(case, role)
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        item = _role_file(
            u,
            case,
            run["id"],
            "single-file",
            b"task_id,date,state\nt1,2025-02-03T09:00:00+09:00,planned\n",
        )
    result = _assign_role_inputs(case, run, "tasks", [item["id"]])

    assert result["selected_input_ids"] == [item["id"]]
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        selected = document.inputs_for_run(u, run["id"])
        assert len(selected) == 1
        assert selected[0]["role_id"] == "tasks"
        current = workflow.run_by_id(u, run["id"])
        readiness_run = {
            **current,
            "input_selection_closed_at": u.timestamp,
            "selection_finalized_at": u.timestamp,
        }
        assert input_flow.input_ready(
            readiness_run,
            selected,
            required_role_ids={"tasks"},
            role_defined=True,
            role_digests={"tasks": input_flow.digest(role)},
            u=u,
        )
        assert not input_flow.input_ready(
            readiness_run,
            [{**selected[0], "document_version_id": str(uuid4())}, *selected[1:]],
            required_role_ids={"tasks"},
            role_defined=True,
            role_digests={"tasks": input_flow.digest(role)},
            u=u,
        )
        assert not input_flow.input_ready(
            readiness_run,
            selected,
            required_role_ids={"tasks"},
            role_defined=True,
            role_digests={"tasks": "changed-role"},
            u=u,
        )
        proofs = readiness_run["settings_snapshot"]["_verified_role_inputs"]
        changed_proof = {
            **proofs["tasks"],
            "inputs": {
                **proofs["tasks"]["inputs"],
                selected[0]["id"]: {
                    **proofs["tasks"]["inputs"][selected[0]["id"]],
                    "snapshot_digest": "changed-content",
                },
            },
        }
        stale_run = {
            **readiness_run,
            "settings_snapshot": {
                **readiness_run["settings_snapshot"],
                "_verified_role_inputs": {"tasks": changed_proof},
            },
        }
        assert not input_flow.input_ready(
            stale_run,
            selected,
            required_role_ids={"tasks"},
            role_defined=True,
            role_digests={"tasks": digest(role)},
            u=u,
        )
        workflow.close_input_selection(u, current, ["direct"], pending=False)
        input_flow.try_generation(u, run["id"], case["app"])
        assert len(u.rows("jobs", run_id=run["id"], kind="generate_report")) == 1


def test_역할선택_Patch는_역할당_두파일을_거부한다(input_case):
    case = input_case
    role = {**PLAN["input_roles"][0], "required": True}
    run = _start_role_run(case, role)
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        inputs = [
            _role_file(
                u,
                case,
                run["id"],
                "first-conflict",
                b"task_id,date,state\nt1,2025-02-03T09:00:00+09:00,planned\n",
            ),
            _role_file(
                u,
                case,
                run["id"],
                "second-conflict",
                b"task_id,date,state\nt2,2025-02-04T09:00:00+09:00,completed\n",
            ),
        ]
    with pytest.raises(AppError) as error:
        _assign_role_inputs(case, run, "tasks", [item["id"] for item in inputs])

    assert error.value.status == 422
    assert error.value.info["code"] == "INVALID_CONTENT"
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        assert workflow.run_by_id(u, run["id"])["state_version"] == run["state_version"]
        assert all(
            document.input_item_by_id(u, item["id"])["role_id"] is None
            for item in inputs
        )
