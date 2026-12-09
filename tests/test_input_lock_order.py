"""입력 API와 Worker의 PostgreSQL 잠금 순서를 실제 경합으로 검증한다."""

from threading import Event, Thread
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event

from app.bootstrap import Runtime
from app.core.config import Config
from app.main import create_app
from app.modules.auth.service import csrf, issue_session
from app.modules.document import service as document
from app.modules.workflow import service as workflow
from app.modules.workflow.jobs import claim_job, live_job
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from app.workers.processing import finish_call
from scripts.seed import seed


class StopAfterInputLock(Exception):
    """경합 재현 후 입력 행을 잠근 시점에서 Worker 트랜잭션을 끝낸다."""


@pytest.fixture
def input_lock_case(postgres_database_url, tmp_path, validate_pdf_test_fonts):
    regular, bold = validate_pdf_test_fonts
    config = Config(
        _env_file=None,
        app_env="test",
        use_test_adapters=True,
        cookie_secure=False,
        database_url=postgres_database_url,
        document_index_backend="memory",
        storage_dir=tmp_path / "storage",
        session_secret="input-lock-race-test-secret",
        origin="http://testserver",
        pdf_font_regular=regular,
        pdf_font_bold=bold,
    )
    runtime = Runtime(config)
    metadata.create_all(runtime.engine)
    ids = seed(runtime.engine)
    app = create_app(config)
    app.state.runtime = runtime

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        sessions = {
            actor: issue_session(u, actor)
            for actor in (ids["author"], ids["recipient"])
        }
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
            SimpleNamespace(command_key=f"input-lock:{uuid4()}"),
        )
        run_id = created["run"]["id"]
        worker_item = document.select_input(
            u,
            ids["author"],
            {"source_kind": "direct", "client_filename": "worker.txt"},
            {"run_id": run_id},
            {},
            SimpleNamespace(command_key=f"worker-input:{uuid4()}"),
        )
        api_item = document.select_input(
            u,
            ids["author"],
            {"source_kind": "direct", "client_filename": "api.txt"},
            {"run_id": run_id},
            {},
            SimpleNamespace(command_key=f"api-input:{uuid4()}"),
        )
        u.change("input_items", {"id": worker_item["id"]}, status="acquiring")
        pending_job = workflow.register_job(
            u,
            "extract_document",
            worker_item["id"],
            ids["author"],
            workflow_id=created["workflow"]["id"],
            run_id=run_id,
            input_ref={"upload_id": str(uuid4())},
            effect_key=f"input-lock:{uuid4()}",
        )
        job = claim_job(u, pending_job["id"], "input-lock-race")

    yield {
        "app": app,
        "runtime": runtime,
        "ids": ids,
        "sessions": sessions,
        "run_id": run_id,
        "worker_item": worker_item,
        "api_item": api_item,
        "job": job,
    }
    runtime.telemetry.shutdown()
    runtime.engine.dispose()


def _race_request(case, actor: str, input_id: str, result: list) -> None:
    runtime = case["runtime"]
    token = case["sessions"][actor]
    with TestClient(case["app"], raise_server_exceptions=False) as client:
        client.cookies.set("haejwo_session", token)
        result.append(
            client.post(
                f"/api/v1/inputs/{input_id}/failure",
                json={"error_code": "SOURCE_COLLECTION_FAILED"},
                headers={
                    "Origin": runtime.config.origin,
                    "X-CSRF-Token": csrf(runtime.config.session_secret, token),
                    "Idempotency-Key": str(uuid4()),
                },
            )
        )


def _race_worker(case, result: list) -> None:
    runtime = case["runtime"]
    job = case["job"]
    try:
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            live_job(u, job)
            finish_call(u, job, runtime, {}, None)
    except Exception as error:
        result.append(error)


@pytest.mark.parametrize("unauthorized", [False, True])
def test_입력_api와_worker_행잠금_경합을_재현한다(
    input_lock_case, monkeypatch, unauthorized
):
    from app.modules.workflow import jobs as workflow_jobs
    from app.workers import processing

    case = input_lock_case
    api_actor = case["ids"]["recipient"] if unauthorized else case["ids"]["author"]
    api_input_id = case["worker_item"]["id"] if unauthorized else case["api_item"]["id"]
    api_ready_for_run_lock, release_api = Event(), Event()
    worker_attempted_owner_lock = Event()
    worker_has_run_lock, worker_waiting_for_item = Event(), Event()
    api_results, worker_results = [], []
    sqlstates = []
    engine = case["runtime"].engine

    def observe_database_error(exception_context):
        error = exception_context.original_exception
        sqlstates.append(getattr(error, "sqlstate", None))

    event.listen(engine, "handle_error", observe_database_error)
    original_run_access = document.run_access
    original_run_by_id = processing.workflow.run_by_id
    original_input_by_id = processing.document.input_item_by_id
    original_user_by_id = workflow_jobs.user_by_id

    def pause_api_after_input_lock(u, run_id, actor, write=False, **kwargs):
        if actor == api_actor and not api_ready_for_run_lock.is_set():
            api_ready_for_run_lock.set()
            assert release_api.wait(10)
        return original_run_access(u, run_id, actor, write, **kwargs)

    def record_worker_run_lock(u, run_id, *, lock=False):
        row = original_run_by_id(u, run_id, lock=lock)
        if lock:
            worker_has_run_lock.set()
        return row

    def record_worker_owner_lock(u, user_id, *, lock=False):
        if lock:
            worker_attempted_owner_lock.set()
        return original_user_by_id(u, user_id, lock=lock)

    def stop_after_worker_input_lock(u, input_id, *, lock=False):
        if lock:
            worker_waiting_for_item.set()
        row = original_input_by_id(u, input_id, lock=lock)
        if lock:
            raise StopAfterInputLock
        return row

    monkeypatch.setattr(document, "run_access", pause_api_after_input_lock)
    monkeypatch.setattr(processing.workflow, "run_by_id", record_worker_run_lock)
    monkeypatch.setattr(workflow_jobs, "user_by_id", record_worker_owner_lock)
    monkeypatch.setattr(
        processing.document, "input_item_by_id", stop_after_worker_input_lock
    )

    api_thread = Thread(
        target=_race_request,
        args=(case, api_actor, api_input_id, api_results),
        name="input-api",
    )
    api_thread.start()
    assert api_ready_for_run_lock.wait(10)

    worker_thread = Thread(
        target=_race_worker, args=(case, worker_results), name="input-worker"
    )
    worker_thread.start()

    try:
        assert worker_attempted_owner_lock.wait(10)
        if unauthorized:
            assert worker_waiting_for_item.wait(10)
        else:
            assert not worker_has_run_lock.wait(0.25)
    finally:
        release_api.set()

    api_thread.join(15)
    worker_thread.join(15)
    assert not api_thread.is_alive()
    assert not worker_thread.is_alive()
    assert len(api_results) == 1
    event.remove(engine, "handle_error", observe_database_error)

    if unauthorized:
        assert api_results[0].status_code == 404
        assert len(worker_results) == 1
        assert isinstance(worker_results[0], StopAfterInputLock)
        assert "40P01" not in sqlstates, sqlstates
    else:
        assert api_results[0].status_code == 200
        assert worker_has_run_lock.is_set()
        assert len(worker_results) == 1
        assert isinstance(worker_results[0], StopAfterInputLock)
        assert "40P01" not in sqlstates, sqlstates
