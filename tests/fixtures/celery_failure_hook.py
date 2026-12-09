"""실제 Celery 프로세스의 테스트 외부 효과를 응답 직전에 멈춘다."""

import os
import time
from pathlib import Path

from celery.signals import task_postrun, worker_init


@worker_init.connect(weak=False)
def install_effect_barrier(sender=None, **kwargs):
    from time import monotonic

    from app.workers import celery_app as worker_module
    from app.workers import engine as engine_module

    if os.environ.get("HAEJWO_TEST_VISIBILITY_TIMEOUT"):
        worker_module.celery_app.conf.broker_transport_options = {
            **worker_module.celery_app.conf.broker_transport_options,
            "visibility_timeout": int(os.environ["HAEJWO_TEST_VISIBILITY_TIMEOUT"]),
        }

    original_runtime = worker_module.runtime
    original_execute = worker_module.execute
    pre_effect_jobs = set(
        os.environ.get("HAEJWO_TEST_PRE_EFFECT_JOB_IDS", "").split(",")
    )

    def execute_with_pre_effect_barrier(
        runtime, job_id, worker="local-worker", parent=None
    ):
        if job_id not in pre_effect_jobs:
            return original_execute(runtime, job_id, worker, parent)
        before_claim = monotonic()
        job = engine_module.claim(runtime, job_id, worker)
        if not job:
            return False
        control = Path(os.environ["HAEJWO_TEST_EFFECT_CONTROL_DIR"])
        (control / f"{job_id}.claimed-before-effect").touch()
        release = control / f"{job_id}.release-before-effect"
        deadline = time.monotonic() + 30
        while not release.exists():
            if time.monotonic() >= deadline:
                raise TimeoutError("test pre-effect release timed out")
            time.sleep(0.02)
        return engine_module._execute_claimed(runtime, job, before_claim)

    worker_module.execute = execute_with_pre_effect_barrier

    def runtime_with_barrier():
        runtime = original_runtime()
        if getattr(runtime.adapters, "_issue34_barrier_installed", False):
            return runtime
        original_notify = runtime.adapters.notify
        control = Path(os.environ["HAEJWO_TEST_EFFECT_CONTROL_DIR"])
        paused = set(os.environ.get("HAEJWO_TEST_PAUSE_REQUEST_IDS", "").split(","))

        def notify(integration, target, text):
            provider_ref = original_notify(integration, target, text)
            request_id = text.partition("request_id=")[2].partition("&")[0]
            if request_id in paused:
                (control / f"{request_id}.effect").touch()
                deadline = time.monotonic() + 30
                release = control / f"{request_id}.release"
                while not release.exists():
                    if time.monotonic() >= deadline:
                        raise TimeoutError("test external effect release timed out")
                    time.sleep(0.02)
                (control / f"{request_id}.returned").touch()
            return provider_ref

        runtime.adapters.notify = notify
        runtime.adapters._issue34_barrier_installed = True
        return runtime

    worker_module.runtime = runtime_with_barrier


@task_postrun.connect(weak=False)
def record_task_completion(task_id=None, **kwargs):
    control = Path(os.environ["HAEJWO_TEST_EFFECT_CONTROL_DIR"])
    name = os.environ["HAEJWO_TEST_WORKER_NAME"]
    with (control / f"{name}.tasks").open("a", encoding="ascii") as result:
        result.write(f"{task_id}\n")


@worker_init.connect(weak=False)
def record_worker_ready(**kwargs):
    control = Path(os.environ["HAEJWO_TEST_EFFECT_CONTROL_DIR"])
    name = os.environ["HAEJWO_TEST_WORKER_NAME"]
    (control / f"{name}.ready").touch()
