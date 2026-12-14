"""격리한 Redis/Celery worker 재시작과 실행권 복구를 검증한다."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from threading import Barrier, Event, Thread
from uuid import uuid4

import pytest
from sqlalchemy.engine import make_url

from app.core.config import Config
from app.core.exceptions import AppError, rate_limit_error
from app.modules.delivery.service import reserve_send_capacity
from app.modules.workflow import jobs as workflow_jobs
from app.modules.workflow.jobs import (
    claim_job,
    fail_job,
    limits,
    live_job,
    record_send_start,
    recover_expired_jobs,
    success,
)
from app.modules.workflow.service import register_job
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from app.workers.engine import (
    dispatch_options,
    mark_published,
    recover,
    reserve_dispatch,
)
from scripts.seed import seed
from tests.fixtures.pdf_fonts import pdf_font_paths


def _wait_for(path: Path, worker: subprocess.Popen, timeout: float = 15) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return
        if worker.poll() is not None:
            raise AssertionError(f"Celery worker exited early: {worker.returncode}")
        time.sleep(0.03)
    raise AssertionError(f"Timed out waiting for {path.name}")


def _start_worker(
    *,
    env: dict[str, str],
    name: str,
    queue: str,
    control: Path,
) -> subprocess.Popen:
    worker_env = {
        **os.environ,
        **env,
        "HAEJWO_TEST_WORKER_NAME": name,
    }
    worker = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "celery",
            "-A",
            "app.workers.celery_app:celery_app",
            "worker",
            "--pool=solo",
            "--concurrency=1",
            f"--queues={queue}",
            f"--hostname={name}@%h",
            "--loglevel=WARNING",
            "--without-gossip",
            "--without-mingle",
            "--without-heartbeat",
            "--include=tests.fixtures.celery_failure_hook",
        ],
        cwd=Path(__file__).parents[1],
        env=worker_env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _wait_for(control / f"{name}.ready", worker)
        return worker
    except BaseException:
        _stop_worker(worker, hard=True)
        raise


def _stop_worker(worker: subprocess.Popen, *, hard: bool = False) -> None:
    if worker.poll() is not None:
        return
    try:
        if hard:
            worker.kill()
        else:
            worker.send_signal(signal.SIGTERM)
        worker.wait(timeout=15)
    except ProcessLookupError:
        worker.wait(timeout=10)
    except subprocess.TimeoutExpired:
        worker.kill()
        worker.wait(timeout=10)


def _stop_workers(workers: list[subprocess.Popen]) -> None:
    failures = []
    for worker in reversed(workers):
        try:
            _stop_worker(worker)
        except Exception as exc:  # noqa: BLE001 - still stop every owned process
            failures.append(exc)
    if failures:
        raise failures[0]


def _wait_for_task(control: Path, worker: subprocess.Popen, name: str, job_id: str):
    task_log = control / f"{name}.tasks"
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if (
            task_log.exists()
            and job_id in task_log.read_text(encoding="ascii").splitlines()
        ):
            return
        if worker.poll() is not None:
            raise AssertionError(f"Celery worker exited early: {worker.returncode}")
        time.sleep(0.03)
    raise AssertionError(f"Celery task {job_id} did not finish")


def _effect_files(storage_root: Path) -> list[Path]:
    return list((storage_root.parent / "mailbox").glob("notification-*.txt"))


def test_worker_startup_timeout_terminates_created_process(monkeypatch, tmp_path):
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])

    def timeout(*_args, **_kwargs):
        raise TimeoutError("worker readiness timed out")

    monkeypatch.setattr(subprocess, "Popen", lambda *_args, **_kwargs: process)
    monkeypatch.setattr(sys.modules[__name__], "_wait_for", timeout)
    try:
        with pytest.raises(TimeoutError, match="readiness timed out"):
            _start_worker(env={}, name="timeout-worker", queue="test", control=tmp_path)
        assert process.poll() is not None
    finally:
        _stop_worker(process, hard=True)


def test_early_exception_still_stops_every_started_worker():
    workers = [
        subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        for _ in range(2)
    ]
    try:
        with pytest.raises(RuntimeError, match="injected before next worker startup"):
            try:
                raise RuntimeError("injected before next worker startup")
            finally:
                _stop_workers(workers)
        assert all(worker.poll() is not None for worker in workers)
    finally:
        _stop_workers(workers)


@pytest.mark.parametrize(
    ("error", "status", "retry_delay"),
    [
        pytest.param(AppError("INVALID_CONTENT", 422), "failed", None, id="failure"),
        pytest.param(
            AppError(
                "INTEGRATION_UNAVAILABLE",
                503,
                retryable=True,
                external_result="not_started",
            ),
            "retry_wait",
            (5, 6),
            id="default-backoff",
        ),
        pytest.param(
            AppError("RESULT_UNKNOWN", external_result="unknown", retryable=True),
            "unknown",
            None,
            id="unconfirmed-result",
        ),
        pytest.param(
            rate_limit_error({"Retry-After": "12.5"}),
            "retry_wait",
            (12.5, 12.5),
            id="provider-retry-after",
        ),
    ],
)
def test_작업_실패는_오류와_재시도_또는_대조_일정을_저장한다(
    celery_runtime, error, status, retry_delay
):
    runtime, ids, *_ = celery_runtime
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        registered = register_job(u, "store_backup", str(uuid4()), ids["author"])
        claimed = claim_job(u, registered["id"], "failure-test-worker")
        assert claimed is not None

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        failed_at = u.timestamp
        fail_job(u, claimed, error)

    with runtime.engine.connect() as connection:
        u = UnitOfWork(connection)
        job = u.get("jobs", claimed["id"])
        attempt = u.get("job_attempts", claimed["attempt_id"])

    assert job["status"] == status
    assert job["lease_owner"] is None
    assert job["lease_until"] is None
    assert job["error_code"] == attempt["error_code"] == error.info["code"]
    assert job["error_info"] == attempt["error_info"] == error.info
    assert attempt["finished_at"] == failed_at
    assert attempt["outcome"] == ("unknown" if status == "unknown" else "failed")
    assert job["next_attempt_at"] == job["next_dispatch_at"]
    if retry_delay is None:
        assert job["next_attempt_at"] is None
    else:
        seconds = (job["next_attempt_at"] - failed_at).total_seconds()
        assert retry_delay[0] <= seconds <= retry_delay[1]
    if status == "unknown":
        assert job["unknown_since"] == failed_at
        assert job["next_reconcile_at"] == failed_at + timedelta(seconds=30)
        assert job["reconcile_count"] == 0
    else:
        assert job["unknown_since"] is None
        assert job["next_reconcile_at"] is None


def test_대기열_배치에_다른_사용자의_작업을_포함한다(celery_runtime):
    runtime, ids, *_ = celery_runtime

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        for number in range(40):
            register_job(
                u,
                "notify",
                str(uuid4()),
                ids["author"],
                effect_key=f"issue6:busy:{number}",
            )
        waiting = register_job(
            u,
            "notify",
            str(uuid4()),
            ids["reviewer"],
            effect_key="issue6:other-owner",
        )
        waiting_id = waiting["id"]

    reserved = reserve_dispatch(runtime)

    assert len(reserved) == 32
    assert waiting_id in reserved


def test_오래된_사용자_작업이_먼저_등록돼도_반복_배치마다_공정하게_전달한다(
    celery_runtime,
):
    runtime, ids, *_ = celery_runtime
    jobs_by_owner = {ids["author"]: [], ids["reviewer"]: []}

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        registration_times = {
            ids["author"]: u.timestamp - timedelta(days=2),
            ids["reviewer"]: u.timestamp - timedelta(days=1),
        }
        for owner_id, job_ids in jobs_by_owner.items():
            for number in range(80):
                job = register_job(
                    u,
                    "notify",
                    str(uuid4()),
                    owner_id,
                    effect_key=f"issue6:fair:{owner_id}:{number}",
                )
                u.change(
                    "jobs",
                    {"id": job["id"]},
                    created_at=registration_times[owner_id],
                )
                job_ids.append(job["id"])

    selected_ids = set()
    for _ in range(5):
        reserved = reserve_dispatch(runtime)
        assert len(reserved) == 32
        assert selected_ids.isdisjoint(reserved)
        selected_ids.update(reserved)
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            counts = Counter(u.get("jobs", job_id)["owner_id"] for job_id in reserved)
            assert counts == Counter({ids["author"]: 16, ids["reviewer"]: 16})
        for job_id in reserved:
            mark_published(runtime, job_id)

    assert selected_ids == set(
        jobs_by_owner[ids["author"]] + jobs_by_owner[ids["reviewer"]]
    )


def test_발송량_한도_만료후_재개한다(celery_runtime):
    runtime, ids, *_ = celery_runtime

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        integration = u.one("integrations", user_id=ids["author"], provider="google")
        messages = [
            u.add(
                "delivery_messages",
                sender_integration_id=integration["id"],
                status="accepted",
                accepted_at=u.timestamp,
                access_state="inaccessible",
            )
            for _ in range(100)
        ]
        with pytest.raises(AppError, match="PROVIDER_RATE_LIMIT"):
            reserve_send_capacity(u, integration, str(uuid4()))

        u.change(
            "delivery_messages",
            {"id": messages[0]["id"]},
            accepted_at=u.timestamp - timedelta(hours=24, seconds=1),
        )
        reserve_send_capacity(u, integration, str(uuid4()))


@pytest.mark.parametrize("uncertain_status", ("sending", "unknown"))
def test_동시_발송은_sending_unknown_예약을_포함해_계정_한도를_넘지_않는다(
    celery_runtime, uncertain_status
):
    runtime, ids, *_ = celery_runtime
    barrier = Barrier(2)
    sends = []

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        integration = u.one("integrations", user_id=ids["author"], provider="google")
        for _ in range(98):
            u.add(
                "delivery_messages",
                sender_integration_id=integration["id"],
                status="accepted",
                accepted_at=u.timestamp,
                access_state="inaccessible",
            )

        existing = u.add(
            "delivery_messages",
            sender_integration_id=integration["id"],
            status=uncertain_status,
            access_state="inaccessible",
        )
        existing_job = register_job(
            u,
            "send_message",
            existing["id"],
            ids["author"],
            effect_key=f"issue6:reserved:{uncertain_status}:{uuid4()}",
        )
        existing_job = claim_job(u, existing_job["id"], "prior-worker")
        record_send_start(u, existing_job["attempt_id"], {})

        for _ in range(2):
            message = u.add(
                "delivery_messages",
                sender_integration_id=integration["id"],
                status="pending",
                access_state="inaccessible",
            )
            job = register_job(
                u,
                "send_message",
                message["id"],
                ids["author"],
                effect_key=f"issue6:concurrent:{uuid4()}",
            )
            job = claim_job(u, job["id"], "concurrent-worker")
            sends.append((message["id"], job["attempt_id"]))

    def send(message_id: str, attempt_id: str) -> str:
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            current = u.get("integrations", integration["id"])
            barrier.wait(timeout=10)
            try:
                reserved = reserve_send_capacity(u, current, message_id)
            except AppError as error:
                assert error.info["code"] == "PROVIDER_RATE_LIMIT"
                return "limited"
            u.change(
                "delivery_messages",
                {"id": message_id},
                status="sending",
                sender_integration_id=reserved["id"],
            )
            record_send_start(u, attempt_id, {})
            return "reserved"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = [pool.submit(send, *item) for item in sends]
        results = [future.result(timeout=20) for future in outcomes]

    assert Counter(results) == Counter({"reserved": 1, "limited": 1})
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        current = u.get("integrations", integration["id"])
        with pytest.raises(AppError) as error:
            reserve_send_capacity(u, current, str(uuid4()))
        assert error.value.info["code"] == "PROVIDER_RATE_LIMIT"


def test_작업_종류별_시간_제한과_큐_분리를_검증한다():
    assert limits({"kind": "send_message"}) == (90, 120, 30)
    assert limits({"kind": "transcribe"}) == (9000, 180, 45)
    assert limits({"kind": "extract_document"}) == (600, 180, 45)
    assert dispatch_options({"kind": "transcribe"}) == {
        "queue": "long",
        "time_limit": 9005,
    }
    assert dispatch_options({"kind": "notify"}) == {
        "queue": "short",
        "time_limit": 65,
    }


@pytest.mark.parametrize(
    "kind",
    (
        "notify",
        "send_message",
        "collect_document",
        "extract_document",
        "generate_report",
        "transcribe",
        "purge_data",
    ),
)
def test_작업_종류별_시도_기한_초과_결과를_차단하고_미실행_작업을_복구한다(
    celery_runtime, kind
):
    runtime, ids, *_ = celery_runtime

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        registered = register_job(
            u,
            kind,
            str(uuid4()),
            ids["author"],
            effect_key=f"issue6:expired:{kind}:{uuid4()}",
        )
        job_id = registered["id"]
        job = claim_job(u, job_id, "expired-worker")
        attempt = u.get("job_attempts", job["attempt_id"])
        u.change(
            "job_attempts",
            {"id": attempt["id"]},
            started_at=u.timestamp - timedelta(seconds=limits(job)[0] + 1),
        )

        with pytest.raises(AppError) as error:
            success(u, job, {"result": str(uuid4())})
        assert error.value.info["code"] == "JOB_TIMEOUT"
        assert u.get("jobs", job_id)["status"] == "running"
        assert attempt["effect_started_at"] is None
        assert recover_expired_jobs(u)
        assert u.get("jobs", job_id)["status"] == "pending"
        assert u.get("job_attempts", attempt["id"])["outcome"] == "failed"

        with pytest.raises(AppError) as stale_error:
            live_job(u, job)
        assert stale_error.value.info["code"] != "JOB_TIMEOUT"


@pytest.mark.parametrize("expired_boundary", ("lease", "attempt"))
def test_lease_갱신은_행_잠금_대기_후_만료된_기한을_거부한다(
    celery_runtime, monkeypatch, expired_boundary
):
    runtime, ids, *_ = celery_runtime
    monkeypatch.setattr(workflow_jobs, "limits", lambda _job: (30, 60, 1))

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        registered = register_job(
            u,
            "notify",
            str(uuid4()),
            ids["author"],
            effect_key=f"issue225:{expired_boundary}:{uuid4()}",
        )
        claimed = claim_job(u, registered["id"], "lease-boundary-worker")
        assert claimed is not None

    renew_started = Event()
    renew_returned = Event()
    started_at = []
    result = []
    errors = []
    worker = None
    original_renew_lease = workflow_jobs.renew_lease

    def observe_renewal(u, job):
        started_at.append(u.timestamp)
        renew_started.set()
        try:
            return original_renew_lease(u, job)
        finally:
            renew_returned.set()

    def run_renewal():
        try:
            result.append(workflow_jobs.renew(runtime, claimed))
        except BaseException as error:  # report worker-thread failures in the test
            errors.append(error)

    monkeypatch.setattr(workflow_jobs, "renew_lease", observe_renewal)

    try:
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            u.get("jobs", claimed["id"], lock=True)
            worker = Thread(target=run_renewal)
            worker.start()
            assert renew_started.wait(timeout=5)
            deadline = started_at[0] + timedelta(seconds=1.5)

            if expired_boundary == "lease":
                expected_lease_until = deadline
                u.change(
                    "jobs", {"id": claimed["id"]}, lease_until=expected_lease_until
                )
            else:
                expected_lease_until = started_at[0] + timedelta(seconds=60)
                u.change(
                    "jobs", {"id": claimed["id"]}, lease_until=expected_lease_until
                )
                u.change(
                    "job_attempts",
                    {"id": claimed["attempt_id"]},
                    started_at=deadline - timedelta(seconds=30),
                )

            lock_wait_deadline = time.monotonic() + 5
            lock_waiting = False
            while time.monotonic() < lock_wait_deadline:
                with runtime.engine.connect() as check_connection:
                    lock_waiting = check_connection.exec_driver_sql(
                        """
                        SELECT EXISTS (
                            SELECT 1
                            FROM pg_stat_activity
                            WHERE datname = current_database()
                              AND wait_event_type = 'Lock'
                              AND position('FROM jobs' in query) > 0
                              AND position('FOR UPDATE' in query) > 0
                              AND pid <> pg_backend_pid()
                        )
                        """
                    ).scalar_one()
                if lock_waiting:
                    break
                time.sleep(0.02)

            assert lock_waiting, "renew_lease did not wait for the PostgreSQL job lock"
            assert started_at[0] < deadline
            time.sleep(max(0, (deadline - u.clock()).total_seconds()) + 0.2)
            assert not renew_returned.is_set()
    finally:
        if worker:
            worker.join(timeout=5)

    assert not worker.is_alive()
    assert errors == []
    assert result == [False]

    with runtime.engine.connect() as connection:
        job = UnitOfWork(connection).get("jobs", claimed["id"])
    assert job["lease_until"] == expected_lease_until
    assert job["lease_owner"] == claimed["lease_owner"]
    assert job["lease_epoch"] == claimed["lease_epoch"]


def test_lease_갱신은_중복_실행권과_오래된_epoch를_거부하고_유효한_heartbeat를_허용한다(
    celery_runtime,
):
    runtime, ids, *_ = celery_runtime
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        registered = register_job(
            u,
            "notify",
            str(uuid4()),
            ids["author"],
            effect_key=f"issue225:fencing:{uuid4()}",
        )
        claimed = claim_job(u, registered["id"], "lease-fencing-worker")
        assert claimed is not None
        assert claim_job(u, registered["id"], "duplicate-worker") is None

    with runtime.engine.connect() as connection:
        original_lease_until = UnitOfWork(connection).get("jobs", claimed["id"])[
            "lease_until"
        ]

    for stale_claim in (
        {**claimed, "lease_epoch": claimed["lease_epoch"] - 1},
        {**claimed, "lease_owner": "previous-worker"},
    ):
        assert workflow_jobs.renew(runtime, stale_claim) is False
        with runtime.engine.connect() as connection:
            job = UnitOfWork(connection).get("jobs", claimed["id"])
        assert job["lease_until"] == original_lease_until

    assert workflow_jobs.renew(runtime, claimed) is True
    with runtime.engine.connect() as connection:
        renewed_lease_until = UnitOfWork(connection).get("jobs", claimed["id"])[
            "lease_until"
        ]
    assert renewed_lease_until > original_lease_until


def test_worker_재시작은_저장된_AI예약을_unknown으로_복구한다(celery_runtime):
    runtime, ids, *_ = celery_runtime
    assert not runtime.config.uses_real_ai
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        job = register_job(
            u,
            "generate_report",
            str(uuid4()),
            ids["author"],
            effect_key=f"issue170:expired-ai:{uuid4()}",
        )
        claimed = claim_job(u, job["id"], "expired-ai-worker")
        assert claimed is not None
        attempt = u.get("job_attempts", claimed["attempt_id"])
        u.change(
            "job_attempts",
            {"id": attempt["id"]},
            started_at=u.timestamp - timedelta(seconds=limits(claimed)[0] + 1),
            effect_started_at=u.timestamp - timedelta(seconds=1),
            usage_state="reserved",
            input_token_estimate=100,
            output_token_limit=8000,
            reserved_cost_microusd=321,
            pricing_snapshot={
                "model": "fixture-model",
                "input_price": 1000,
                "output_price": 1000,
                "estimate_basis": "fixture",
            },
        )

    recover(runtime)

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        recovered_job = u.get("jobs", job["id"])
        recovered_attempt = u.get("job_attempts", attempt["id"])
        assert recovered_job["status"] == "unknown"
        assert recovered_attempt["usage_state"] == "unknown"
        assert recovered_attempt["reserved_cost_microusd"] == 321


@pytest.fixture
def celery_broker_config_guard():
    from app.workers import celery_app as worker_module

    celery = worker_module.celery_app
    original_broker_url = celery.conf.broker_url
    yield celery, original_broker_url
    assert celery.conf.broker_url == original_broker_url


@pytest.fixture
def celery_runtime(
    postgres_database_url, tmp_path, monkeypatch, celery_broker_config_guard
):
    redis_url = os.environ.get("HAEJWO_TEST_REDIS_URL")
    if not redis_url:
        pytest.skip("HAEJWO_TEST_REDIS_URL 격리 Redis가 필요합니다.")
    redis = make_url(redis_url)
    if redis.host != "127.0.0.1" or not redis.port:
        pytest.fail("격리 Redis는 localhost 포트로 지정하세요.", pytrace=False)

    control = tmp_path / "celery-control"
    storage_root = tmp_path / "storage"
    control.mkdir()
    regular, bold = pdf_font_paths()
    runtime_config = Config(
        app_env="test",
        database_url=str(postgres_database_url),
        redis_url=redis_url,
        storage_dir=storage_root,
        document_index_backend="memory",
        use_test_adapters=True,
        pdf_font_regular=regular,
        pdf_font_bold=bold,
    )
    from app.bootstrap import Runtime

    runtime = Runtime(runtime_config)
    metadata.create_all(runtime.engine)
    ids = seed(runtime.engine)
    env = {
        "APP_ENV": "test",
        "DATABASE_URL": str(postgres_database_url),
        "REDIS_URL": redis_url,
        "STORAGE_DIR": str(storage_root),
        "DOCUMENT_INDEX_BACKEND": "memory",
        "USE_TEST_ADAPTERS": "true",
        "PDF_FONT_REGULAR": runtime_config.pdf_font_regular,
        "PDF_FONT_BOLD": runtime_config.pdf_font_bold,
        "HAEJWO_TEST_EFFECT_CONTROL_DIR": str(control),
    }
    monkeypatch.setenv("REDIS_URL", redis_url)
    from app.workers import celery_app as worker_module

    celery, previous_broker_url = celery_broker_config_guard
    worker_module.celery_app.conf.broker_url = redis_url
    try:
        yield runtime, ids, control, storage_root, env, worker_module.celery_app
    finally:
        worker_module.celery_app.conf.broker_url = previous_broker_url
        runtime.engine.dispose()


def test_celery_worker_crash_late_result_and_restart_never_repeat_external_effect(
    celery_runtime,
):
    runtime, ids, control, storage_root, env, celery = celery_runtime
    queue = f"issue34-{uuid4().hex}"
    env = {
        **env,
        "HAEJWO_TEST_PAUSE_REQUEST_IDS": "",
    }
    owner = ids["author"]
    requests = {}
    jobs = {}
    workerflow = str(uuid4())

    from app.modules.reminder.service import create_request

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.add("workflows", id=workerflow, owner_id=owner, start_key=str(uuid4()))
        integration = u.one("integrations", user_id=owner, provider="google")
        destination = u.add(
            "channel_destinations",
            user_id=owner,
            integration_id=integration["id"],
            provider="google",
            target_ref="private",
            enabled=True,
        )
        for name in ("pre_effect", "crash", "late", "success"):
            request = create_request(u, owner, workerflow, "receipt", str(uuid4()))
            notice = u.add(
                "notification_deliveries",
                request_id=request["id"],
                destination_id=destination["id"],
                channel="google",
                notification_key=f"test:{request['id']}",
                status="pending",
                planned_at=u.timestamp,
            )
            job = register_job(u, "notify", notice["id"], owner, workflow_id=workerflow)
            requests[name] = request["id"]
            jobs[name] = {"job_id": job["id"], "notice_id": notice["id"]}

    env["HAEJWO_TEST_PAUSE_REQUEST_IDS"] = ",".join(
        (requests["crash"], requests["late"])
    )
    env["HAEJWO_TEST_PRE_EFFECT_JOB_IDS"] = jobs["pre_effect"]["job_id"]
    workers: list[subprocess.Popen] = []
    try:
        worker1 = _start_worker(
            env=env, name="issue34-worker-1", queue=queue, control=control
        )
        workers.append(worker1)
        celery.tasks["haejwo.execute"].apply_async(
            args=[jobs["pre_effect"]["job_id"]],
            task_id=jobs["pre_effect"]["job_id"],
            queue=queue,
        )
        _wait_for(
            control / f"{jobs['pre_effect']['job_id']}.claimed-before-effect", worker1
        )
        # 실행권은 획득했지만 외부 효과 시작 기록 전인 Worker를 종료한다.
        _stop_worker(worker1, hard=True)
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            job = u.get("jobs", jobs["pre_effect"]["job_id"])
            u.change("jobs", {"id": job["id"]}, lease_until=u.timestamp)
        recover(runtime)
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            job = u.get("jobs", jobs["pre_effect"]["job_id"])
            attempt = u.one("job_attempts", job_id=job["id"])
            assert job["status"] == "pending"
            assert attempt["effect_started_at"] is None
            assert attempt["outcome"] == "failed"
            assert (
                u.get("notification_deliveries", jobs["pre_effect"]["notice_id"])[
                    "status"
                ]
                == "pending"
            )

        # 다음 Worker가 새 실행권을 얻고 정상 외부 효과를 완료하도록 연다.
        (control / f"{jobs['pre_effect']['job_id']}.release-before-effect").touch()
        worker2 = _start_worker(
            env=env, name="issue34-worker-2", queue=queue, control=control
        )
        workers.append(worker2)
        celery.tasks["haejwo.execute"].apply_async(
            args=[jobs["pre_effect"]["job_id"]],
            task_id=jobs["pre_effect"]["job_id"],
            queue=queue,
        )
        _wait_for_task(
            control, worker2, "issue34-worker-2", jobs["pre_effect"]["job_id"]
        )
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            job = u.get("jobs", jobs["pre_effect"]["job_id"])
            attempts = sorted(
                u.rows("job_attempts", job_id=job["id"]),
                key=lambda attempt: attempt["lease_epoch"],
            )
            assert job["status"] == "succeeded"
            assert job["lease_epoch"] == 2
            assert len(attempts) == 2
            assert attempts[0]["effect_started_at"] is None
            assert attempts[1]["effect_started_at"] is not None
        assert len(_effect_files(storage_root)) == 1

        _stop_worker(worker2)
        worker3 = _start_worker(
            env=env, name="issue34-worker-3", queue=queue, control=control
        )
        workers.append(worker3)
        celery.tasks["haejwo.execute"].apply_async(
            args=[jobs["crash"]["job_id"]], task_id=jobs["crash"]["job_id"], queue=queue
        )
        _wait_for(control / f"{requests['crash']}.effect", worker3)
        # TestAdapters가 외부 효과 파일을 만든 뒤, 응답을 반환하기 전에 실제 Celery 프로세스를 강제 종료한다.
        _stop_worker(worker3, hard=True)

        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            job = u.get("jobs", jobs["crash"]["job_id"])
            u.change("jobs", {"id": job["id"]}, lease_until=u.timestamp)
        recover(runtime)
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            assert u.get("jobs", jobs["crash"]["job_id"])["status"] == "unknown"
            assert (
                u.get("notification_deliveries", jobs["crash"]["notice_id"])["status"]
                == "unknown"
            )

        worker4 = _start_worker(
            env=env, name="issue34-worker-4", queue=queue, control=control
        )
        workers.append(worker4)
        celery.tasks["haejwo.execute"].apply_async(
            args=[jobs["crash"]["job_id"]], task_id=jobs["crash"]["job_id"], queue=queue
        )
        _wait_for_task(control, worker4, "issue34-worker-4", jobs["crash"]["job_id"])
        assert len(_effect_files(storage_root)) == 2

        # 늦은 응답 경합: 외부 효과 후 실행권을 회수하고, 구 워커가 결과를 반환해도 unknown이 유지된다.
        celery.tasks["haejwo.execute"].apply_async(
            args=[jobs["late"]["job_id"]], task_id=jobs["late"]["job_id"], queue=queue
        )
        _wait_for(control / f"{requests['late']}.effect", worker4)
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            job = u.get("jobs", jobs["late"]["job_id"])
            u.change("jobs", {"id": job["id"]}, lease_until=u.timestamp)
        recover(runtime)
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            assert u.get("jobs", jobs["late"]["job_id"])["status"] == "unknown"
        (control / f"{requests['late']}.release").touch()
        _wait_for(control / f"{requests['late']}.returned", worker4)
        _wait_for_task(control, worker4, "issue34-worker-4", jobs["late"]["job_id"])
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            assert u.get("jobs", jobs["late"]["job_id"])["status"] == "unknown"
            assert (
                u.get("notification_deliveries", jobs["late"]["notice_id"])["status"]
                == "unknown"
            )
        assert len(_effect_files(storage_root)) == 3

        # 정상 성공 후 프로세스를 재시작해 같은 Job ID가 다시 전달되어도 외부 효과는 1회다.
        celery.tasks["haejwo.execute"].apply_async(
            args=[jobs["success"]["job_id"]],
            task_id=jobs["success"]["job_id"],
            queue=queue,
        )
        _wait_for_task(control, worker4, "issue34-worker-4", jobs["success"]["job_id"])
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            assert u.get("jobs", jobs["success"]["job_id"])["status"] == "succeeded"
            assert (
                u.get("notification_deliveries", jobs["success"]["notice_id"])["status"]
                == "sent"
            )
        assert len(_effect_files(storage_root)) == 4
        _stop_worker(worker4)

        worker5 = _start_worker(
            env=env, name="issue34-worker-5", queue=queue, control=control
        )
        workers.append(worker5)
        for name in ("pre_effect", "crash", "late", "success"):
            celery.tasks["haejwo.execute"].apply_async(
                args=[jobs[name]["job_id"]], task_id=jobs[name]["job_id"], queue=queue
            )
        for name in ("pre_effect", "crash", "late", "success"):
            _wait_for_task(control, worker5, "issue34-worker-5", jobs[name]["job_id"])
        assert len(_effect_files(storage_root)) == 4
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            assert u.get("jobs", jobs["pre_effect"]["job_id"])["status"] == "succeeded"
            assert u.get("jobs", jobs["crash"]["job_id"])["status"] == "unknown"
            assert u.get("jobs", jobs["late"]["job_id"])["status"] == "unknown"
            assert u.get("jobs", jobs["success"]["job_id"])["status"] == "succeeded"
            attempts = u.rows("job_attempts", job_id=jobs["crash"]["job_id"])
            assert len(attempts) == 1
            assert attempts[0]["outcome"] == "unknown"
    finally:
        _stop_workers(workers)


def test_redis가_미확인_작업을_재전달해도_외부_효과를_반복하지_않는다(
    celery_runtime,
):
    runtime, ids, control, storage_root, env, celery = celery_runtime
    queue = f"issue5-{uuid4().hex}"
    owner = ids["author"]
    workflow_id = str(uuid4())
    env["HAEJWO_TEST_VISIBILITY_TIMEOUT"] = "1"
    env["HAEJWO_TEST_PAUSE_REQUEST_IDS"] = ""
    requests = {}
    jobs = {}

    from app.modules.reminder.service import create_request

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.add("workflows", id=workflow_id, owner_id=owner, start_key=str(uuid4()))
        integration = u.add(
            "integrations",
            user_id=owner,
            provider="slack",
            account_ref="test-slack-workspace",
            granted_scopes=["slack_send"],
            encrypted_credentials={"fixture": True},
            status="active",
        )
        destination = u.add(
            "channel_destinations",
            user_id=owner,
            integration_id=integration["id"],
            provider="slack",
            target_ref="private",
            enabled=True,
        )
        for name in ("before-effect", "after-effect"):
            request = create_request(u, owner, workflow_id, "receipt", str(uuid4()))
            delivery = u.add(
                "notification_deliveries",
                request_id=request["id"],
                destination_id=destination["id"],
                channel="slack",
                notification_key=f"issue5:{request['id']}",
                status="pending",
                planned_at=u.timestamp,
            )
            job = register_job(
                u, "notify", delivery["id"], owner, workflow_id=workflow_id
            )
            requests[name] = request["id"]
            jobs[name] = {"id": job["id"], "delivery_id": delivery["id"]}

    env["HAEJWO_TEST_PRE_EFFECT_JOB_IDS"] = jobs["before-effect"]["id"]
    env["HAEJWO_TEST_PAUSE_REQUEST_IDS"] = requests["after-effect"]
    workers: list[subprocess.Popen] = []
    try:
        worker1 = _start_worker(
            env=env, name="issue5-worker-1", queue=queue, control=control
        )
        workers.append(worker1)
        celery.tasks["haejwo.execute"].apply_async(
            args=[jobs["before-effect"]["id"]],
            task_id=jobs["before-effect"]["id"],
            queue=queue,
        )
        _wait_for(
            control / f"{jobs['before-effect']['id']}.claimed-before-effect", worker1
        )
        _stop_worker(worker1, hard=True)
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            job = u.get("jobs", jobs["before-effect"]["id"])
            u.change("jobs", {"id": job["id"]}, lease_until=u.timestamp)
        recover(runtime)
        (control / f"{jobs['before-effect']['id']}.release-before-effect").touch()

        worker2 = _start_worker(
            env=env, name="issue5-worker-2", queue=queue, control=control
        )
        workers.append(worker2)
        _wait_for_task(control, worker2, "issue5-worker-2", jobs["before-effect"]["id"])
        assert (control / "issue5-worker-2.tasks").read_text(
            encoding="ascii"
        ).splitlines().count(jobs["before-effect"]["id"]) == 1
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            job = u.get("jobs", jobs["before-effect"]["id"])
            attempts = sorted(
                u.rows("job_attempts", job_id=job["id"]),
                key=lambda attempt: attempt["lease_epoch"],
            )
            assert job["status"] == "succeeded"
            assert job["lease_epoch"] == 2
            assert len(attempts) == 2
            assert attempts[0]["effect_started_at"] is None
            assert attempts[1]["effect_started_at"] is not None
        assert len(_effect_files(storage_root)) == 1

        celery.tasks["haejwo.execute"].apply_async(
            args=[jobs["after-effect"]["id"]],
            task_id=jobs["after-effect"]["id"],
            queue=queue,
        )
        _wait_for(control / f"{requests['after-effect']}.effect", worker2)
        _stop_worker(worker2, hard=True)
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            job = u.get("jobs", jobs["after-effect"]["id"])
            u.change("jobs", {"id": job["id"]}, lease_until=u.timestamp)
        recover(runtime)
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            assert u.get("jobs", jobs["after-effect"]["id"])["status"] == "unknown"

        worker3 = _start_worker(
            env=env, name="issue5-worker-3", queue=queue, control=control
        )
        workers.append(worker3)
        _wait_for_task(control, worker3, "issue5-worker-3", jobs["after-effect"]["id"])
        assert (control / "issue5-worker-3.tasks").read_text(
            encoding="ascii"
        ).splitlines().count(jobs["after-effect"]["id"]) == 1
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            job = u.get("jobs", jobs["after-effect"]["id"])
            attempt = u.one("job_attempts", job_id=job["id"])
            assert job["status"] == "unknown"
            assert len(u.rows("job_attempts", job_id=job["id"])) == 1
            assert attempt["outcome"] == "unknown"
            assert attempt["effect_started_at"] is not None
            assert attempt["provider_result_ref"] is None
            assert job["next_reconcile_at"] == job["unknown_since"] + timedelta(
                seconds=30
            )
            assert (
                u.get("notification_deliveries", jobs["after-effect"]["delivery_id"])[
                    "status"
                ]
                == "unknown"
            )
            delivery = u.get(
                "notification_deliveries", jobs["after-effect"]["delivery_id"]
            )
            assert delivery["provider_ref"] is None
        assert len(_effect_files(storage_root)) == 2

        # 첫 대조 시점에도 제공자 참조가 없어 자동 대조를 진행할 수 없고,
        # 작업은 unknown으로 남아 추가 예약 없이 수동 확인이 필요하다.
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            u.change(
                "jobs",
                {"id": jobs["after-effect"]["id"]},
                next_reconcile_at=u.timestamp,
            )
        from app.workers.reconciliation import reconcile_due

        reconcile_due(runtime)
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            job = u.get("jobs", jobs["after-effect"]["id"])
            assert job["status"] == "unknown"
            assert job["reconcile_count"] == 0
            assert job["next_reconcile_at"] is None
    finally:
        _stop_workers(workers)
