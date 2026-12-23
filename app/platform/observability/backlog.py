"""회원 API에서 수집하는 공유 대기열 지표. 복제본 간에는 max로 집계한다."""

from collections.abc import Iterable

import sqlalchemy as sa
from opentelemetry.metrics import CallbackOptions, Meter, Observation
from sqlalchemy.engine import Engine

from app.modules.workflow import JOB_LIMITS
from app.modules.workflow.jobs import COMPANY_REGISTRATION_JOBS
from app.platform.database.schema import metadata
from app.platform.database.store import now, utc


def read_backlog(engine: Engine) -> dict[str, tuple[int, float]]:
    jobs = metadata.tables["jobs"].c
    timestamp = now()
    due = sa.func.coalesce(jobs.next_attempt_at, jobs.created_at)
    query = (
        sa.select(jobs.kind, sa.func.count(), sa.func.min(due))
        .where(
            jobs.status.in_(("pending", "retry_wait")),
            jobs.access_state == "active",
            jobs.expires_at > timestamp,
            due <= timestamp,
        )
        .group_by(jobs.kind)
    )
    result = dict.fromkeys(JOB_LIMITS.keys() | COMPANY_REGISTRATION_JOBS, (0, 0.0))
    with engine.connect() as connection:
        for kind, count, oldest in connection.execute(query):
            if kind in result:
                result[kind] = count, (timestamp - utc(oldest)).total_seconds()
    return result


def register_backlog(meter: Meter, engine: Engine) -> None:
    def counts(options: CallbackOptions) -> Iterable[Observation]:
        for kind, (count, _) in read_backlog(engine).items():
            yield Observation(count, {"job.kind": kind})

    def ages(options: CallbackOptions) -> Iterable[Observation]:
        for kind, (_, seconds) in read_backlog(engine).items():
            yield Observation(seconds, {"job.kind": kind})

    meter.create_observable_gauge("haejwo.job.backlog", callbacks=[counts])
    meter.create_observable_gauge("haejwo.job.oldest_wait", callbacks=[ages], unit="s")
