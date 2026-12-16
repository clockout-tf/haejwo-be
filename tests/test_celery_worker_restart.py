"""격리한 Redis/Celery worker 재시작과 실행권 복구를 검증한다."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy.engine import make_url

from app.core.config import Config
from app.modules.workflow.jobs import (
    claim_job,
    limits,
)
from app.modules.workflow.service import register_job
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from app.workers.engine import (
    recover,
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
