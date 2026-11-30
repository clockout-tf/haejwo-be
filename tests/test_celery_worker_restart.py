"""격리한 Redis/Celery worker 재시작과 실행권 복구를 검증한다."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy.engine import make_url

from app.core.config import Config
from app.modules.workflow.service import register_job
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from app.workers.engine import recover
from scripts.seed import seed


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
    _wait_for(control / f"{name}.ready", worker)
    return worker


def _stop_worker(worker: subprocess.Popen, *, hard: bool = False) -> None:
    if worker.poll() is not None:
        return
    if hard:
        worker.kill()
    else:
        worker.send_signal(signal.SIGTERM)
    worker.wait(timeout=15)


def _completed_tasks(control: Path, worker_name: str) -> list[str]:
    path = control / f"{worker_name}.tasks"
    return path.read_text(encoding="ascii").splitlines() if path.exists() else []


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


def _font_path(environment_key: str, linux_path: str) -> str:
    candidates = (
        os.environ.get(environment_key, ""),
        linux_path,
        "/System/Library/Fonts/Supplemental/AppleGothic.ttf",
    )
    return next(path for path in candidates if path and Path(path).exists())


@pytest.fixture
def celery_runtime(postgres_database_url, tmp_path, monkeypatch):
    redis_url = os.environ.get("HAEJWO_TEST_REDIS_URL")
    if not redis_url:
        pytest.skip("HAEJWO_TEST_REDIS_URL 격리 Redis가 필요합니다.")
    redis = make_url(redis_url)
    if redis.host != "127.0.0.1" or not redis.port:
        pytest.fail("격리 Redis는 localhost 포트로 지정하세요.", pytrace=False)

    control = tmp_path / "celery-control"
    storage_root = tmp_path / "storage"
    control.mkdir()
    runtime_config = Config(
        app_env="test",
        database_url=str(postgres_database_url),
        redis_url=redis_url,
        storage_dir=storage_root,
        document_index_backend="memory",
        use_test_adapters=True,
        pdf_font_regular=_font_path(
            "PDF_FONT_REGULAR", "/usr/share/fonts/truetype/nanum/NanumGothic.ttf"
        ),
        pdf_font_bold=_font_path(
            "PDF_FONT_BOLD", "/usr/share/fonts/truetype/nanum/NanumGothicBold.ttf"
        ),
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

    worker_module.celery_app.conf.broker_url = redis_url
    yield runtime, ids, control, storage_root, env, worker_module.celery_app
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
        for name in ("crash", "late", "success"):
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
    worker1 = _start_worker(
        env=env, name="issue34-worker-1", queue=queue, control=control
    )
    workers = [worker1]
    try:
        celery.tasks["haejwo.execute"].apply_async(
            args=[jobs["crash"]["job_id"]], task_id=jobs["crash"]["job_id"], queue=queue
        )
        _wait_for(control / f"{requests['crash']}.effect", worker1)
        # TestAdapters가 외부 효과 파일을 만든 뒤, 응답을 반환하기 전에 실제 Celery 프로세스를 강제 종료한다.
        _stop_worker(worker1, hard=True)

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

        worker2 = _start_worker(
            env=env, name="issue34-worker-2", queue=queue, control=control
        )
        workers.append(worker2)
        celery.tasks["haejwo.execute"].apply_async(
            args=[jobs["crash"]["job_id"]], task_id=jobs["crash"]["job_id"], queue=queue
        )
        _wait_for_task(control, worker2, "issue34-worker-2", jobs["crash"]["job_id"])
        assert len(_effect_files(storage_root)) == 1

        # 늦은 응답 경합: 외부 효과 후 실행권을 회수하고, 구 워커가 결과를 반환해도 unknown이 유지된다.
        celery.tasks["haejwo.execute"].apply_async(
            args=[jobs["late"]["job_id"]], task_id=jobs["late"]["job_id"], queue=queue
        )
        _wait_for(control / f"{requests['late']}.effect", worker2)
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            job = u.get("jobs", jobs["late"]["job_id"])
            u.change("jobs", {"id": job["id"]}, lease_until=u.timestamp)
        recover(runtime)
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            assert u.get("jobs", jobs["late"]["job_id"])["status"] == "unknown"
        (control / f"{requests['late']}.release").touch()
        _wait_for(control / f"{requests['late']}.returned", worker2)
        _wait_for_task(control, worker2, "issue34-worker-2", jobs["late"]["job_id"])
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            assert u.get("jobs", jobs["late"]["job_id"])["status"] == "unknown"
            assert (
                u.get("notification_deliveries", jobs["late"]["notice_id"])["status"]
                == "unknown"
            )
        assert len(_effect_files(storage_root)) == 2

        # 정상 성공 후 프로세스를 재시작해 같은 Job ID가 다시 전달되어도 외부 효과는 1회다.
        celery.tasks["haejwo.execute"].apply_async(
            args=[jobs["success"]["job_id"]],
            task_id=jobs["success"]["job_id"],
            queue=queue,
        )
        _wait_for_task(control, worker2, "issue34-worker-2", jobs["success"]["job_id"])
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            assert u.get("jobs", jobs["success"]["job_id"])["status"] == "succeeded"
            assert (
                u.get("notification_deliveries", jobs["success"]["notice_id"])["status"]
                == "sent"
            )
        assert len(_effect_files(storage_root)) == 3
        _stop_worker(worker2)

        worker3 = _start_worker(
            env=env, name="issue34-worker-3", queue=queue, control=control
        )
        workers.append(worker3)
        for name in ("crash", "late", "success"):
            celery.tasks["haejwo.execute"].apply_async(
                args=[jobs[name]["job_id"]], task_id=jobs[name]["job_id"], queue=queue
            )
        for name in ("crash", "late", "success"):
            _wait_for_task(control, worker3, "issue34-worker-3", jobs[name]["job_id"])
        assert len(_effect_files(storage_root)) == 3
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            assert u.get("jobs", jobs["crash"]["job_id"])["status"] == "unknown"
            assert u.get("jobs", jobs["late"]["job_id"])["status"] == "unknown"
            assert u.get("jobs", jobs["success"]["job_id"])["status"] == "succeeded"
            attempts = u.rows("job_attempts", job_id=jobs["crash"]["job_id"])
            assert len(attempts) == 1
            assert attempts[0]["outcome"] == "unknown"
    finally:
        for worker in reversed(workers):
            _stop_worker(worker, hard=worker is worker1 and worker.poll() is None)
