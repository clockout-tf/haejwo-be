"""입력 선택 종료와 전체 준비 게이트를 PostgreSQL에서 검증한다."""

from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.adapters import JsonObject
from app.core.config import Config
from app.core.exceptions import AppError
from app.modules.classification import initialize_policy
from app.modules.document import service as document
from app.modules.document.extraction import ExtractedDocument
from app.modules.workflow import service as workflow
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork, create_engine
from app.platform.observability import Telemetry
from app.platform.storage.files import LocalStorage, create_ref
from app.use_cases import input_flow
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
        self.discover_queries: list[str] = []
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
        self.discover_queries.append(title_query)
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
            "storage": storage,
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
    # 이 helper는 생성 성공 경로를 검증하므로 승인된 입력 등급을 명시한다.
    # 미확정 기본 L2 차단은 test_input_classification에서 별도로 검증한다.
    initialize_policy(u, "document", doc["id"], "L1", owner_id)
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
