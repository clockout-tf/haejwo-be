"""입력 선택 종료와 전체 준비 게이트를 PostgreSQL에서 검증한다."""

from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.core.adapters import JsonObject
from app.core.config import Config
from app.core.exceptions import AppError
from app.modules.document import service as document
from app.modules.document.extraction import ExtractedDocument
from app.modules.workflow import service as workflow
from app.modules.workflow.pc import claim as claim_pc
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork, create_engine
from app.platform.observability import Telemetry
from app.platform.storage.files import LocalStorage, create_ref
from app.use_cases import input_flow
from app.use_cases.pc_flow import perform_read, read_context
from app.use_cases.pc_flow import result as submit_pc_result
from app.workers.engine import execute as execute_job
from scripts.seed import seed


def _test_config(**overrides: str) -> Config:
    return Config(
        _env_file=None,
        _secrets_dir=None,
        app_env="test",
        use_test_adapters=True,
        **overrides,
    )


@pytest.fixture
def input_case(postgres_database_url, tmp_path):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    ids = seed(engine)
    storage = LocalStorage(tmp_path / "objects")
    config = _test_config(
        generation_model="test-generation", review_model="test-review"
    )
    app = SimpleNamespace(command_key="input-readiness-test", config=config)
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        created = workflow.start(
            u,
            ids["author"],
            {
                "template_id": ids["template"],
                "input_modes": ["direct"],
                "source_ids": [],
            },
            {},
            {},
            app,
        )
    yield {
        "engine": engine,
        "ids": ids,
        "app": app,
        "storage": storage,
        **created,
    }
    engine.dispose()


class CollectionAdapter:
    def __init__(self) -> None:
        self.files: list[JsonObject] = []
        self.collection_error: AppError | None = None
        self.extraction_error: AppError | None = None

    def discover(
        self,
        integration: JsonObject,
        folder: str,
        start: datetime,
        end: datetime,
        title_query: str = "",
    ) -> list[JsonObject]:
        return self.files

    def collect(
        self, integration: JsonObject, folder: str, file_id: str
    ) -> tuple[bytes, str, str, datetime | None]:
        if self.collection_error:
            raise self.collection_error
        return b"collected input", "source.txt", "text/plain", None

    def extract(self, data: bytes, name: str, media: str) -> ExtractedDocument:
        if self.extraction_error:
            raise self.extraction_error
        from app.modules.document.extraction import txt_extract

        return txt_extract(data)


@pytest.fixture
def collection_case(postgres_database_url, tmp_path):
    engine = create_engine(postgres_database_url)
    config = _test_config(
        generation_model="test-generation", review_model="test-review"
    )
    telemetry = Telemetry(config)
    try:
        metadata.create_all(engine)
        ids = seed(engine)
        storage = LocalStorage(tmp_path / "objects")
        adapter = CollectionAdapter()
        runtime = SimpleNamespace(
            engine=engine,
            adapters=adapter,
            storage=storage,
            config=config,
            telemetry=telemetry,
            search=SimpleNamespace(),
            command_key="start",
        )
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            integration = u.one(
                "integrations", user_id=ids["author"], provider="google"
            )
            device = u.add(
                "devices",
                user_id=ids["author"],
                last_seen_at=u.timestamp,
                revoked_at=None,
            )
            drive_source = u.add(
                "sources",
                user_id=ids["author"],
                kind="drive",
                purpose="input",
                integration_id=integration["id"],
                device_id=None,
                locator="fixture-folder",
                status="active",
            )
            pc_source = u.add(
                "sources",
                user_id=ids["author"],
                kind="pc",
                purpose="input",
                integration_id=None,
                device_id=device["id"],
                locator="fixture-pc",
                status="active",
            )
            created = workflow.start(
                u,
                ids["author"],
                {
                    "template_id": ids["template"],
                    "input_modes": ["automatic", "direct"],
                    "source_ids": [drive_source["id"], pc_source["id"]],
                },
                {},
                {},
                runtime,
            )
        yield {
            "engine": engine,
            "ids": ids,
            "runtime": runtime,
            "integration": integration,
            "device": device,
            "drive_source": drive_source,
            "pc_source": pc_source,
            **created,
        }
    finally:
        try:
            telemetry.shutdown()
        finally:
            engine.dispose()


def _add_input(u, run_id, key, status, version_id=None):
    return u.add(
        "input_items",
        run_id=run_id,
        input_key=key,
        source_kind="direct",
        client_filename=f"{key}.txt",
        status=status,
        document_version_id=version_id,
    )


def test_잠금으로_조회한_입력은_다른_트랜잭션이_변경할_수_없다(input_case):
    engine = input_case["engine"]
    with engine.begin() as connection:
        item = _add_input(
            UnitOfWork(connection), input_case["run"]["id"], "lock", "acquiring"
        )

    with engine.begin() as locked_connection:
        locked = document.input_item_by_id(
            UnitOfWork(locked_connection), item["id"], lock=True
        )
        assert locked["id"] == item["id"]
        with pytest.raises(sa.exc.DBAPIError) as failure:
            with engine.begin() as other_connection:
                other_connection.execute(sa.text("SET LOCAL lock_timeout = '100ms'"))
                UnitOfWork(other_connection).change(
                    "input_items", {"id": item["id"]}, client_filename="changed.txt"
                )
        assert failure.value.orig.sqlstate == "55P03"


def _add_valid_input(u, case, run_id, key):
    owner_id = case["ids"]["author"]
    document_id, version_id = str(uuid4()), str(uuid4())
    doc = u.add(
        "documents",
        id=document_id,
        owner_id=owner_id,
        source_id=None,
        external_id=None,
        title=f"{key}.txt",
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
        f"{key}.txt",
        "text/plain",
        "유효한 입력".encode(),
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
        extracted_text="유효한 입력",
        extraction_metadata={},
    )
    u.change("documents", {"id": doc["id"]}, latest_version_id=version["id"])
    return _add_input(u, run_id, key, "valid", version["id"])


def _stage_input_upload(case, item, filename, content):
    actor = case["ids"]["author"]
    runtime = case["runtime"] if "runtime" in case else case["app"]
    runtime.command_key = f"reserve:{uuid4()}"
    with case["engine"].begin() as connection:
        upload = document.reserve_upload(
            UnitOfWork(connection),
            actor,
            {
                "purpose": "input",
                "size_bytes": len(content),
                "filename": filename,
                "media_type": "text/plain",
                "run_id": item["run_id"],
                "input_id": item["id"],
            },
            {},
            {},
            runtime,
        )
    runtime.command_key = f"upload:{uuid4()}"
    with case["engine"].begin() as connection:
        document.upload_content(
            UnitOfWork(connection),
            actor,
            content,
            {"upload_id": upload["id"]},
            {},
            runtime,
        )
    runtime.command_key = f"attach:{uuid4()}"
    with case["engine"].begin() as connection:
        result = document.attach_input(
            UnitOfWork(connection),
            actor,
            {"upload_id": upload["id"]},
            {"input_id": item["id"]},
            {},
            runtime,
        )
        job = UnitOfWork(connection).one(
            "jobs", kind="extract_document", target_id=item["id"]
        )
    return result, job


def test_소유_실행_잠금은_다른_트랜잭션의_변경을_막는다(input_case):
    engine = input_case["engine"]
    run_id = input_case["run"]["id"]
    owner = input_case["ids"]["author"]
    outsider = input_case["ids"]["outsider"]
    with engine.begin() as connection:
        with pytest.raises(AppError) as denied:
            workflow.owned_run(UnitOfWork(connection), run_id, outsider)
        assert denied.value.status == 404

    with engine.begin() as locked_connection:
        run = workflow.owned_run(
            UnitOfWork(locked_connection), run_id, owner, lock=True
        )
        assert run["id"] == run_id
        with pytest.raises(sa.exc.DBAPIError) as failure:
            with engine.begin() as other_connection:
                other_connection.execute(sa.text("SET LOCAL lock_timeout = '100ms'"))
                UnitOfWork(other_connection).change(
                    "workflow_runs", {"id": run_id}, status="blocked"
                )
        assert failure.value.orig.sqlstate == "55P03"


def test_선택입력하나라도확보중이면생성준비가되지않는다(input_case):
    case = input_case
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        run_id = case["run"]["id"]
        _add_valid_input(u, case, run_id, "ready")
        _add_input(u, run_id, "pending", "acquiring")
        document.close_selection(
            u,
            case["ids"]["author"],
            {"input_modes": ["direct"]},
            {"run_id": run_id},
            {},
            case["app"],
        )

        assert not input_flow.input_ready(
            u.get("workflow_runs", run_id), document.inputs_for_run(u, run_id)
        )


def test_실패입력은제외처리한뒤유효입력으로생성준비된다(input_case):
    case = input_case
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        run_id = case["run"]["id"]
        _add_valid_input(u, case, run_id, "ready")
        failed = _add_input(u, run_id, "broken", "failed")
        document.close_selection(
            u,
            case["ids"]["author"],
            {"input_modes": ["direct"]},
            {"run_id": run_id},
            {},
            case["app"],
        )

        assert not input_flow.input_ready(
            u.get("workflow_runs", run_id), document.inputs_for_run(u, run_id)
        )
        result = input_flow.resolve_input(
            u,
            case["ids"]["author"],
            {"action": "exclude"},
            {"input_id": failed["id"]},
            {},
            case["app"],
        )

        assert result["status"] == "excluded"
        assert u.get("workflow_runs", run_id)["status"] == "generating"
        assert len(u.rows("jobs", run_id=run_id, kind="generate_report")) == 1


def test_모든입력을제외하면준비상태가되지않는다(input_case):
    case = input_case
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        run_id = case["run"]["id"]
        item = _add_input(u, run_id, "failed", "failed")
        document.close_selection(
            u,
            case["ids"]["author"],
            {"input_modes": ["direct"]},
            {"run_id": run_id},
            {},
            case["app"],
        )
        result = input_flow.resolve_input(
            u,
            case["ids"]["author"],
            {"action": "exclude"},
            {"input_id": item["id"]},
            {},
            case["app"],
        )

        assert result["status"] == "excluded"
        assert u.rows("jobs", run_id=run_id, kind="generate_report") == []
        assert not input_flow.input_ready(
            u.get("workflow_runs", run_id), document.inputs_for_run(u, run_id)
        )


def test_다른사용자는실행입력에접근할수없다(input_case):
    case = input_case
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        item = _add_input(u, case["run"]["id"], "private", "failed")

        with pytest.raises(AppError) as error:
            document.resolve_input(
                u,
                case["ids"]["outsider"],
                {"action": "exclude"},
                {"input_id": item["id"]},
                {},
                case["app"],
            )

        assert error.value.status == 404


def test_Drive_PC_직접입력을병행선택하고_PC_목록에서선택대상을만든다(
    collection_case,
):
    case = collection_case
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        actor = case["ids"]["author"]
        run_id = case["run"]["id"]
        case["runtime"].command_key = "direct-choice"
        document.select_input(
            u,
            actor,
            {"source_kind": "direct", "client_filename": "notes.txt"},
            {"run_id": run_id},
            {},
            case["runtime"],
        )
        case["runtime"].command_key = "drive-choice"
        drive_item = document.select_input(
            u,
            actor,
            {
                "source_kind": "drive",
                "source_id": case["drive_source"]["id"],
                "external_id": "drive-file",
                "client_filename": "drive.txt",
            },
            {"run_id": run_id},
            {},
            case["runtime"],
        )
        listing = u.one(
            "pc_commands",
            source_id=case["pc_source"]["id"],
            action="list",
            status="pending",
        )
        claimed = claim_pc(
            u,
            actor,
            {"device_id": case["device"]["id"]},
            {"command_id": listing["id"]},
            {},
            case["runtime"],
        )
        submit_pc_result(
            u,
            actor,
            {
                "device_id": case["device"]["id"],
                "claim_token": claimed["claim_token"],
                "outcome": "succeeded",
                "files": [
                    {
                        "relative_locator": "team/pc.txt",
                        "filename": "pc.txt",
                        "modified_at": (u.timestamp - timedelta(hours=1)).isoformat(),
                    }
                ],
            },
            {"command_id": listing["id"]},
            {},
            case["runtime"],
        )

        items = u.rows("input_items", run_id=run_id)
        assert {item["source_kind"] for item in items} == {"direct", "drive", "pc"}
        assert next(i for i in items if i["id"] == drive_item["id"])["status"] == (
            "acquiring"
        )
        assert (
            u.one(
                "pc_commands",
                source_id=case["pc_source"]["id"],
                action="read",
                status="pending",
            )
            is not None
        )


def test_Drive_PC_직접파일을모두확보하면생성준비와_Job_1건에확정된다(
    collection_case,
):
    case = collection_case
    runtime = case["runtime"]
    actor = case["ids"]["author"]
    run_id = case["run"]["id"]
    runtime.adapters.files = [{"id": "drive-selected", "name": "drive.txt"}]
    runtime.command_key = "direct-selection"
    with case["engine"].begin() as connection:
        direct = document.select_input(
            UnitOfWork(connection),
            actor,
            {"source_kind": "direct", "client_filename": "direct.txt"},
            {"run_id": run_id},
            {},
            runtime,
        )
    direct, direct_job = _stage_input_upload(
        case, direct, "direct.txt", b"direct content"
    )
    assert direct["status"] == "acquiring"

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        document.close_selection(
            u,
            actor,
            {"input_modes": ["automatic", "direct"]},
            {"run_id": run_id},
            {},
            runtime,
        )
        discovery = u.one(
            "jobs",
            run_id=run_id,
            kind="collect_document",
            target_id=case["drive_source"]["id"],
        )
        listing = u.one(
            "pc_commands",
            source_id=case["pc_source"]["id"],
            action="list",
            status="pending",
        )

    assert execute_job(runtime, discovery["id"])
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        drive_item = u.one(
            "input_items",
            run_id=run_id,
            source_kind="drive",
            external_id="drive-selected",
        )
        drive_job = u.one("jobs", kind="collect_document", target_id=drive_item["id"])
    assert execute_job(runtime, drive_job["id"])
    assert execute_job(runtime, direct_job["id"])

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        list_claim = claim_pc(
            u,
            actor,
            {"device_id": case["device"]["id"]},
            {"command_id": listing["id"]},
            {},
            runtime,
        )
        submit_pc_result(
            u,
            actor,
            {
                "device_id": case["device"]["id"],
                "claim_token": list_claim["claim_token"],
                "outcome": "succeeded",
                "files": [
                    {
                        "relative_locator": "team/pc.txt",
                        "filename": "pc.txt",
                        "modified_at": (u.timestamp - timedelta(hours=1)).isoformat(),
                    }
                ],
            },
            {"command_id": listing["id"]},
            {},
            runtime,
        )
        pc_item = u.one(
            "input_items", run_id=run_id, source_kind="pc", external_id="team/pc.txt"
        )
        assert pc_item["status"] == "acquiring"
        read_command = u.one(
            "pc_commands",
            source_id=case["pc_source"]["id"],
            action="read",
            status="pending",
        )
        read_claim = claim_pc(
            u,
            actor,
            {"device_id": case["device"]["id"]},
            {"command_id": read_command["id"]},
            {},
            runtime,
        )
        pc_content = b"virtual PC source"
        pc_upload = document.reserve_upload(
            u,
            actor,
            {
                "purpose": "pc_result",
                "size_bytes": len(pc_content),
                "filename": "pc.txt",
                "media_type": "text/plain",
                "target_id": read_command["id"],
            },
            {},
            {},
            runtime,
        )
        document.upload_content(
            u,
            actor,
            pc_content,
            {"upload_id": pc_upload["id"]},
            {},
            runtime,
        )
        pc_upload = u.get("upload_reservations", pc_upload["id"])
        pc_body = {
            "device_id": case["device"]["id"],
            "claim_token": read_claim["claim_token"],
            "outcome": "succeeded",
            "upload_ids": [pc_upload["id"]],
            "files": [
                {
                    "relative_locator": "team/pc.txt",
                    "sha256": pc_upload["sha256"],
                    "size_bytes": pc_upload["actual_bytes"],
                    "modified_at": (u.timestamp - timedelta(hours=1)).isoformat(),
                }
            ],
        }
        upload = read_context(
            u, actor, pc_body, {"command_id": read_command["id"]}, {}, runtime
        )
        prepared = perform_read(runtime, upload)

    with case["engine"].begin() as connection:
        submit_pc_result(
            UnitOfWork(connection),
            actor,
            pc_body,
            {"command_id": read_command["id"]},
            {},
            runtime,
            prepared=prepared,
        )

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        run = u.get("workflow_runs", run_id)
        items = u.rows("input_items", run_id=run_id)
        generation_jobs = u.rows("jobs", run_id=run_id, kind="generate_report")
        assert run["status"] == "generating"
        assert input_flow.input_ready(run, items)
        assert {item["source_kind"] for item in items} == {"drive", "pc", "direct"}
        assert all(item["status"] == "valid" for item in items)
        assert len(generation_jobs) == 1


def test_검색_0건과_선택대상_추출실패를서로다르게기록한다(collection_case):
    case = collection_case
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        run_id = case["run"]["id"]
        document.close_selection(
            u,
            case["ids"]["author"],
            {"input_modes": ["automatic", "direct"]},
            {"run_id": run_id},
            {},
            case["runtime"],
        )
        pc_listing = u.one(
            "pc_commands",
            source_id=case["pc_source"]["id"],
            action="list",
            status="pending",
        )
        u.change("pc_commands", {"id": pc_listing["id"]}, status="cancelled")
        discovery = u.one(
            "jobs",
            run_id=run_id,
            kind="collect_document",
            target_id=case["drive_source"]["id"],
        )

    assert execute_job(case["runtime"], discovery["id"])
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        run = u.get("workflow_runs", case["run"]["id"])
        assert run["status"] == "blocked"
        assert run["blocked_stage"] == "input_collection"
        assert u.rows("input_items", run_id=run["id"]) == []

        case["runtime"].command_key = "selected-drive"
        item = document.select_input(
            u,
            case["ids"]["author"],
            {
                "source_kind": "drive",
                "source_id": case["drive_source"]["id"],
                "external_id": "chosen-file",
                "client_filename": "chosen.txt",
            },
            {"run_id": run["id"]},
            {},
            case["runtime"],
        )
        job = u.one("jobs", kind="collect_document", target_id=item["id"])

    case["runtime"].adapters.extraction_error = AppError("EXTRACTION_FAILED", 422)
    assert not execute_job(case["runtime"], job["id"])
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        failed = u.get("input_items", item["id"])
        assert failed["status"] == "failed"
        assert failed["error_code"] == "EXTRACTION_FAILED"


def test_실패한_Drive_입력을resolve로재확보하면새_Job이등록된다(collection_case):
    case = collection_case
    case["runtime"].adapters.extraction_error = AppError("EXTRACTION_FAILED", 422)
    case["runtime"].adapters.files = []
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        discovery = u.one(
            "jobs",
            run_id=case["run"]["id"],
            kind="collect_document",
            target_id=case["drive_source"]["id"],
        )
        listing = u.one(
            "pc_commands",
            source_id=case["pc_source"]["id"],
            action="list",
            status="pending",
        )
        u.change("jobs", {"id": listing["job_id"]}, status="cancelled")
        u.change("pc_commands", {"id": listing["id"]}, status="cancelled")
        document.close_selection(
            u,
            case["ids"]["author"],
            {"input_modes": ["automatic"]},
            {"run_id": case["run"]["id"]},
            {},
            case["runtime"],
        )

    assert execute_job(case["runtime"], discovery["id"])
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("workflow_runs", case["run"]["id"])["status"] == "blocked"
        case["runtime"].command_key = "selected-for-retry"
        item = document.select_input(
            u,
            case["ids"]["author"],
            {
                "source_kind": "drive",
                "source_id": case["drive_source"]["id"],
                "external_id": "retry-file",
                "client_filename": "retry.txt",
            },
            {"run_id": case["run"]["id"]},
            {},
            case["runtime"],
        )
        document.close_selection(
            u,
            case["ids"]["author"],
            {"input_modes": ["automatic"]},
            {"run_id": case["run"]["id"]},
            {},
            case["runtime"],
        )
        initial_job = u.one("jobs", kind="collect_document", target_id=item["id"])

    assert not execute_job(case["runtime"], initial_job["id"])
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        case["runtime"].command_key = "retry-collection"
        resolved, ready_run = document.resolve_input(
            u,
            case["ids"]["author"],
            {"action": "retry"},
            {"input_id": item["id"]},
            {},
            case["runtime"],
        )
        retry_job = u.one(
            "jobs", kind="collect_document", target_id=item["id"], status="pending"
        )
        assert resolved["status"] == "acquiring"
        assert ready_run is None
        assert retry_job["id"] != initial_job["id"]

    case["runtime"].adapters.extraction_error = None
    assert execute_job(case["runtime"], retry_job["id"])
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        run = u.get("workflow_runs", case["run"]["id"])
        assert u.get("input_items", item["id"])["status"] == "valid"
        assert run["status"] == "generating"
        assert input_flow.input_ready(run, document.inputs_for_run(u, run["id"]))
        assert len(u.rows("jobs", run_id=run["id"], kind="generate_report")) == 1


def test_Drive_권한회수후에는원본을가져오지않는다(collection_case):
    case = collection_case
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        case["runtime"].command_key = "revoked-permission"
        item = document.select_input(
            u,
            case["ids"]["author"],
            {
                "source_kind": "drive",
                "source_id": case["drive_source"]["id"],
                "external_id": "protected-file",
                "client_filename": "protected.txt",
            },
            {"run_id": case["run"]["id"]},
            {},
            case["runtime"],
        )
        job = u.one("jobs", kind="collect_document", target_id=item["id"])
        u.change(
            "integrations",
            {"id": case["integration"]["id"]},
            status="disconnected",
            granted_scopes=[],
        )

    assert not execute_job(case["runtime"], job["id"])
    assert case["runtime"].adapters.collection_error is None
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        failed = u.get("input_items", item["id"])
        assert failed["status"] == "failed"
        assert failed["error_code"] == "OAUTH_SCOPE_REQUIRED"
