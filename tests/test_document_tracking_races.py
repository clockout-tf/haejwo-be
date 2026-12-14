"""PostgreSQL race coverage for source tracking and document versions."""

from datetime import datetime, timedelta, timezone
from threading import Event, Thread
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.core.config import Config
from app.core.contracts import SCHEMAS, validate
from app.core.exceptions import AppError
from app.modules.document import service as document
from app.modules.document import tracking
from app.modules.document.extraction import txt_extract
from app.modules.workflow import service as workflow
from app.modules.workflow.pc import claim as claim_pc_command
from app.modules.workflow.service import register_job
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork, create_engine
from app.platform.observability import Telemetry
from app.platform.storage.files import LocalStorage, prepare_object, reserve, stage
from app.use_cases.pc_flow import perform_read, read_context
from app.use_cases.pc_flow import result as submit_pc_result
from app.workers.engine import execute as execute_worker
from scripts.seed import seed


def _test_config() -> Config:
    return Config(
        _env_file=None,
        _secrets_dir=None,
        app_env="test",
        use_test_adapters=True,
    )


def _test_app() -> SimpleNamespace:
    return SimpleNamespace(config=_test_config())


@pytest.fixture
def tracking_race_case(postgres_database_url, tmp_path):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    ids = seed(engine)
    storage = LocalStorage(tmp_path / "objects")
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        integration = u.one("integrations", user_id=ids["author"], provider="google")
        drive_source = u.add(
            "sources",
            user_id=ids["author"],
            kind="drive",
            purpose="input",
            integration_id=integration["id"],
            device_id=None,
            locator="folder",
            status="active",
        )
        drive_doc = u.add(
            "documents",
            owner_id=ids["author"],
            source_id=drive_source["id"],
            external_id="drive-file",
            title="Drive source",
            latest_version_id=None,
            tracked=True,
            expires_at=u.timestamp + timedelta(days=90),
        )
        device = u.add(
            "devices", user_id=ids["author"], last_seen_at=u.timestamp, revoked_at=None
        )
        pc_source = u.add(
            "sources",
            user_id=ids["author"],
            kind="pc",
            purpose="input",
            integration_id=None,
            device_id=device["id"],
            locator="pc-root",
            status="active",
        )
        pc_doc = u.add(
            "documents",
            owner_id=ids["author"],
            source_id=pc_source["id"],
            external_id="pc-file.txt",
            title="PC source",
            latest_version_id=None,
            tracked=True,
            expires_at=u.timestamp + timedelta(days=90),
        )
    yield {
        "engine": engine,
        "ids": ids,
        "storage": storage,
        "integration": integration,
        "drive_source": drive_source,
        "drive_doc": drive_doc,
        "device": device,
        "pc_source": pc_source,
        "pc_doc": pc_doc,
    }
    engine.dispose()


def _runtime(case, adapter):
    config = _test_config()
    telemetry = Telemetry(config)
    return SimpleNamespace(
        engine=case["engine"],
        adapters=adapter,
        storage=case["storage"],
        config=config,
        telemetry=telemetry,
    )


def _save_version(case, doc, source, content, modified_at):
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        return document.persist_document(
            u,
            SimpleNamespace(
                config=_test_config(),
                storage=case["storage"],
                adapters=SimpleNamespace(),
            ),
            {"source_id": source["id"], "external_id": doc["external_id"]},
            {"owner_id": case["ids"]["author"]},
            content,
            "source.txt",
            "text/plain",
            prepared_text=txt_extract(content),
            prepared_object=prepare_object(case["storage"], content),
            source_modified_at=modified_at,
        )


def test_Drive수집중최신문서버전이바뀌면오래된결과는최신본이되지않는다(
    tracking_race_case,
):
    case = tracking_race_case
    old_time = datetime(2026, 11, 1, tzinfo=timezone.utc)
    baseline = _save_version(
        case, case["drive_doc"], case["drive_source"], b"base", old_time
    )
    collecting, release = Event(), Event()
    results = []

    def collect(*_args):
        collecting.set()
        assert release.wait(10)
        return b"stale fetched bytes", "source.txt", "text/plain", old_time

    adapter = SimpleNamespace(
        collect=collect, extract=lambda data, *_: txt_extract(data)
    )
    runtime = _runtime(case, adapter)
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        job = register_job(
            u,
            "track_document",
            case["drive_doc"]["id"],
            case["ids"]["author"],
            effect_key=f"drive-version-race:{uuid4()}",
        )

    thread = Thread(
        target=lambda: results.append(
            execute_worker(runtime, job["id"], "tracking-race")
        )
    )
    thread.start()
    assert collecting.wait(10)
    newer = _save_version(
        case,
        case["drive_doc"],
        case["drive_source"],
        b"newer request version",
        old_time + timedelta(minutes=1),
    )
    release.set()
    thread.join(15)

    assert not thread.is_alive()
    assert results == [False]
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        saved = u.get("documents", case["drive_doc"]["id"])
        assert saved["latest_version_id"] == newer["id"]
        assert saved["last_successful_check_at"] is None
        assert {
            v["id"] for v in u.rows("document_versions", document_id=saved["id"])
        } == {
            baseline["id"],
            newer["id"],
        }
        assert u.get("jobs", job["id"])["error_code"] == "REVISION_CONFLICT"


def test_PC수집기준이후새버전이생기면명령결과를버리고재추적을열어둔다(
    tracking_race_case,
):
    case = tracking_race_case
    base_time = datetime(2026, 11, 1, tzinfo=timezone.utc)
    baseline = _save_version(
        case, case["pc_doc"], case["pc_source"], b"base", base_time
    )
    adapter = SimpleNamespace(extract=lambda data, *_: txt_extract(data))
    runtime = _runtime(case, adapter)
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        job = register_job(
            u,
            "track_document",
            case["pc_doc"]["id"],
            case["ids"]["author"],
            effect_key=f"pc-version-race:{uuid4()}",
        )
    from app.workers.engine import claim as claim_job

    claimed = claim_job(runtime, job["id"], "tracking-race")
    tracking.execute(runtime, claimed)

    content = b"stale pc bytes"
    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        command = u.one("pc_commands", job_id=job["id"], action="read")
        claim = claim_pc_command(
            u,
            case["ids"]["author"],
            {"device_id": case["device"]["id"]},
            {"command_id": command["id"]},
            {},
            _test_app(),
        )
        upload = reserve(
            u,
            case["ids"]["author"],
            {
                "purpose": "pc_result",
                "size_bytes": len(content),
                "filename": "pc.txt",
                "media_type": "text/plain",
                "target_id": command["id"],
            },
            f"pc-stale-upload:{uuid4()}",
        )
        stage(u, case["ids"]["author"], upload["id"], content, case["storage"])
        upload = u.get("upload_reservations", upload["id"])
        unrelated_backup = reserve(
            u,
            case["ids"]["author"],
            {
                "purpose": "backup",
                "size_bytes": 7,
                "filename": "backup.zip",
                "media_type": "application/zip",
                "target_id": command["id"],
            },
            f"pc-stale-unrelated-backup:{uuid4()}",
        )
        stage(
            u,
            case["ids"]["author"],
            unrelated_backup["id"],
            b"backup!",
            case["storage"],
        )
        unrelated_command = u.add(
            "pc_commands",
            owner_id=case["ids"]["author"],
            job_id=job["id"],
            device_id=case["device"]["id"],
            source_id=case["pc_source"]["id"],
            action="read",
            status="claimed",
            command_key=f"pc:stale-unrelated:{uuid4()}",
            target={"document_id": case["pc_doc"]["id"]},
        )
        unrelated_pc_result = reserve(
            u,
            case["ids"]["author"],
            {
                "purpose": "pc_result",
                "size_bytes": 6,
                "filename": "other.txt",
                "media_type": "text/plain",
                "target_id": unrelated_command["id"],
            },
            f"pc-stale-unrelated-result:{uuid4()}",
        )
        stage(
            u,
            case["ids"]["author"],
            unrelated_pc_result["id"],
            b"other!",
            case["storage"],
        )
        body = {
            "device_id": case["device"]["id"],
            "claim_token": claim["claim_token"],
            "outcome": "succeeded",
            "upload_ids": [upload["id"]],
            "files": [
                {
                    "relative_locator": case["pc_doc"]["external_id"],
                    "sha256": upload["sha256"],
                    "size_bytes": upload["actual_bytes"],
                    "modified_at": "2026-11-01T00:00:00Z",
                }
            ],
        }
        context = read_context(
            u,
            case["ids"]["author"],
            body,
            {"command_id": command["id"]},
            {},
            runtime,
        )
        command_id, upload_id = command["id"], upload["id"]
        unrelated_uploads = [
            (unrelated_backup["id"], b"backup!"),
            (unrelated_pc_result["id"], b"other!"),
        ]

    prepared = perform_read(runtime, context)

    newer = _save_version(
        case,
        case["pc_doc"],
        case["pc_source"],
        b"newer request version",
        base_time + timedelta(minutes=1),
    )
    with case["engine"].begin() as connection:
        submit_pc_result(
            UnitOfWork(connection),
            case["ids"]["author"],
            body,
            {"command_id": command_id},
            {},
            runtime,
            prepared=prepared,
        )

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        current = u.get("documents", case["pc_doc"]["id"])
        assert current["latest_version_id"] == newer["id"]
        assert current["last_successful_check_at"] is None
        assert {
            v["id"] for v in u.rows("document_versions", document_id=current["id"])
        } == {
            baseline["id"],
            newer["id"],
        }
        assert u.get("jobs", job["id"])["status"] == "failed"
        failed_job = u.get("jobs", job["id"])
        assert failed_job["error_code"] == "PC_COMMAND_CONFLICT"
        assert failed_job["error_info"]["code"] == failed_job["error_code"]
        validate(SCHEMAS["Job"], workflow.job_dto(failed_job))
        saved_command = u.get("pc_commands", command_id)
        assert saved_command["status"] == "failed"
        assert saved_command["result"]["error_code"] == "PC_COMMAND_CONFLICT"
        reservation = u.get("upload_reservations", upload_id)
        assert reservation["status"] == "released"
        assert reservation["staged_object_key"] is None
        assert u.one(
            "pending_object_deletions", object_key=prepared[0]["staged_object_key"]
        )
        assert u.one("pending_object_deletions", object_key=prepared[3].key)
        for unrelated_id, unrelated_content in unrelated_uploads:
            unrelated = u.get("upload_reservations", unrelated_id)
            assert unrelated["status"] == "staged"
            assert unrelated["staged_object_key"] is not None
            assert not u.one(
                "pending_object_deletions",
                object_key=unrelated["staged_object_key"],
            )
            assert case["storage"].read(unrelated["staged_object_key"]) == (
                unrelated_content
            )

        with pytest.raises(AppError, match="PC_COMMAND_CONFLICT"):
            submit_pc_result(
                u,
                case["ids"]["author"],
                body,
                {"command_id": command_id},
                {},
                runtime,
                prepared=prepared,
            )

        u.change(
            "jobs", {"id": job["id"]}, created_at=u.timestamp - timedelta(seconds=31)
        )
        tracking.tick(u)
        new_jobs = [
            item
            for item in u.rows(
                "jobs", target_id=case["pc_doc"]["id"], kind="track_document"
            )
            if item["id"] != job["id"]
        ]
        assert len(new_jobs) == 1
        assert new_jobs[0]["status"] == "pending"


def test_Drive동일내용재확인은_버전출처시각을유지하고성공시각만갱신한다(
    tracking_race_case,
):
    case = tracking_race_case
    source_modified_at = datetime(2026, 11, 1, tzinfo=timezone.utc)
    baseline = _save_version(
        case,
        case["drive_doc"],
        case["drive_source"],
        b"same source bytes",
        source_modified_at,
    )
    old_success = datetime(2026, 11, 2, tzinfo=timezone.utc)
    with case["engine"].begin() as connection:
        UnitOfWork(connection).change(
            "documents",
            {"id": case["drive_doc"]["id"]},
            last_successful_check_at=old_success,
        )
    adapter = SimpleNamespace(
        collect=lambda *_: (
            b"same source bytes",
            "source.txt",
            "text/plain",
            datetime(2026, 11, 3, tzinfo=timezone.utc),
        ),
        extract=lambda data, *_: txt_extract(data),
    )
    runtime = _runtime(case, adapter)
    with case["engine"].begin() as connection:
        job = register_job(
            UnitOfWork(connection),
            "track_document",
            case["drive_doc"]["id"],
            case["ids"]["author"],
            effect_key=f"drive-same-content:{uuid4()}",
        )

    assert execute_worker(runtime, job["id"], "tracking-same-content")

    with case["engine"].begin() as connection:
        u = UnitOfWork(connection)
        current = u.get("documents", case["drive_doc"]["id"])
        assert current["latest_version_id"] == baseline["id"]
        assert len(u.rows("document_versions", document_id=current["id"])) == 1
        assert u.get("document_versions", baseline["id"])["source_modified_at"] == (
            source_modified_at
        )
        assert current["last_successful_check_at"] > old_success
