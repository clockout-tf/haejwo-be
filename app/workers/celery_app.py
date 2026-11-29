"""Redis에는 DB Job ID만 전달한다. 결과 상태는 PostgreSQL에 기록한다."""

import logging
from time import monotonic

from celery import Celery

from app.bootstrap import Runtime
from app.core.config import Config
from app.platform.database.store import UnitOfWork
from app.platform.observability import correlate, current_traceparent
from app.workers.engine import (
    dispatch_options,
    execute,
    mark_published,
    recover,
    reserve_dispatch,
)

config = Config()
celery_app = Celery("haejwo", broker=config.redis_url)
celery_app.conf.update(
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    task_ignore_result=True,
    worker_prefetch_multiplier=1,
    task_default_queue="short",
    task_routes={
        "haejwo.dispatch": {"queue": "control"},
        "haejwo.recover": {"queue": "control"},
    },
    broker_transport_options={"visibility_timeout": 10800},
    beat_schedule={
        "dispatch-due": {"task": "haejwo.dispatch", "schedule": 5.0},
        "recover": {"task": "haejwo.recover", "schedule": 5.0},
    },
)
_runtime = None


def runtime() -> Runtime:
    global _runtime
    if _runtime is None:
        _runtime = Runtime(config)
    return _runtime


@celery_app.task(name="haejwo.execute")
def execute_job(job_id: str) -> None:
    execute(
        runtime(),
        job_id,
        worker=execute_job.request.hostname or "celery",
        parent=(execute_job.request.headers or {}).get("traceparent"),
    )


@celery_app.task(name="haejwo.dispatch")
def dispatch_due_jobs() -> None:
    rt = runtime()
    for job_id in reserve_dispatch(rt):
        with rt.engine.begin() as conn:
            job = UnitOfWork(conn).one("jobs", id=job_id)
        if not job or job["status"] not in {"pending", "retry_wait"}:
            continue
        try:
            with (
                correlate(job.get("request_id")),
                rt.telemetry.span("job.dispatch", job.get("traceparent")),
            ):
                started = monotonic()
                context = current_traceparent()
                rt.telemetry.call(
                    "redis",
                    "celery_publish",
                    execute_job.apply_async,
                    args=[job_id],
                    headers={"traceparent": context} if context else {},
                    **dispatch_options(job),
                )
                rt.telemetry.measure(
                    "dispatch",
                    round((monotonic() - started) * 1000),
                    {"job.kind": job["kind"], "job.status": "pending"},
                )
                rt.telemetry.event(
                    "application",
                    "job.dispatch",
                    "completed",
                    job_id=job_id,
                    job_kind=job["kind"],
                )
        except Exception:
            # The 15-second reservation expires; do not acknowledge a failed publish.
            logging.getLogger(__name__).warning("job_publish_failed")
            continue
        mark_published(rt, job_id)


@celery_app.task(name="haejwo.recover")
def recover_jobs() -> None:
    recover(runtime())
