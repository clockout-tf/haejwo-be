import json
import logging
from datetime import timedelta
from time import monotonic
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.routing import Route

from app.core.config import Config
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from app.platform.observability import (
    AccessTelemetry,
    Telemetry,
    correlate,
    current_traceparent,
    job_context,
)
from scripts.seed import seed


@pytest.fixture
def telemetry():
    pytest.importorskip("opentelemetry.sdk", reason="observability 추가 의존성 필요")
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
        InMemorySpanExporter,
    )

    spans = InMemorySpanExporter()
    metrics = InMemoryMetricReader()
    instance = Telemetry(
        Config(_env_file=None, app_env="test"),
        span_exporter=spans,
        metric_reader=metrics,
    )
    yield instance, spans, metrics
    instance.shutdown()


def test_오류_응답_완료_후_본문을_다시_보내지_않는다():
    async def fail(request):
        raise RuntimeError("error")

    app = Starlette(routes=[Route("/failure", fail)])
    instance = Telemetry(Config(_env_file=None, app_env="test"))
    wrapped = AccessTelemetry(app, runtime=lambda: SimpleNamespace(telemetry=instance))

    response = TestClient(wrapped).get("/failure")

    assert response.status_code == 500
    assert UUID(response.headers["x-request-id"])


def test_요청에서_작업으로_식별자와_추적_정보가_이어진다(telemetry):
    instance, spans, _ = telemetry
    with correlate() as request_id, instance.span("http.request"):
        context = job_context()
    with (
        correlate(context["request_id"]),
        instance.span("job.execute", context["traceparent"]),
    ):
        assert job_context()["request_id"] == request_id
        assert current_traceparent() is not None

    request, job = spans.get_finished_spans()
    assert UUID(request_id)
    assert request.context.trace_id == job.context.trace_id
    assert job.parent.span_id == request.context.span_id


def test_요청과_외부_호출의_오류가_기록되어도_민감정보는_남지_않는다(telemetry, caplog):
    instance, spans, metrics = telemetry
    secret = "private-token-document-email@example.test"

    async def fail(request):
        raise RuntimeError(secret)

    app = Starlette(routes=[Route("/failure", fail)])
    wrapped = AccessTelemetry(
        app, runtime=lambda: type("Runtime", (), {"telemetry": instance})()
    )
    caplog.set_level(logging.INFO, logger="haejwo.telemetry")
    response = TestClient(wrapped).get(
        "/failure",
        params={"token": secret},
        headers={"Authorization": f"Bearer {secret}"},
    )
    assert response.status_code == 500
    assert UUID(response.headers["x-request-id"])

    with pytest.raises(RuntimeError):
        instance.call(
            "provider", "fixture", lambda: (_ for _ in ()).throw(RuntimeError(secret))
        )

    events = [json.loads(record.message) for record in caplog.records]
    assert any(
        event["event"] == "http.request" and event["status"] == 500 for event in events
    )
    assert secret not in caplog.text
    for span in spans.get_finished_spans():
        assert secret not in repr(span.attributes)
        assert secret not in repr(span.events)
    assert secret not in repr(metrics.get_metrics_data())


def test_외부_호출_성공과_실패의_횟수와_지연이_집계된다(telemetry):
    instance, _, metrics = telemetry
    assert instance.call("provider", "fixture", lambda: "ok") == "ok"
    with pytest.raises(ValueError):
        instance.call(
            "provider", "fixture", lambda: (_ for _ in ()).throw(ValueError())
        )

    data = metrics.get_metrics_data()
    measurements = {
        metric.name: metric
        for resource in data.resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
    }
    counts = measurements["haejwo.provider.count"].data.data_points
    assert {point.attributes["outcome"]: point.value for point in counts} == {
        "completed": 1,
        "failed": 1,
    }
    assert measurements["haejwo.provider.duration"].data.data_points


def test_실제_작업_상태와_대기_시간이_기록된다(
    telemetry, postgres_database_url, caplog
):
    instance, spans, metrics = telemetry
    engine = sa.create_engine(postgres_database_url)
    metadata.create_all(engine)
    ids = seed(engine)
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        job = u.add(
            "jobs",
            owner_id=ids["author"],
            kind="notify",
            target_id=str(uuid4()),
            effect_key=str(uuid4()),
            status="failed",
            attempt_count=1,
            recovery_round=0,
            lease_epoch=0,
            input_ref={},
            reconcile_count=0,
        )
        attempt = u.add(
            "job_attempts",
            job_id=job["id"],
            recovery_round=0,
            attempt_no=1,
            lease_epoch=1,
            started_at=job["created_at"] + timedelta(seconds=7),
        )
    caplog.set_level(logging.INFO, logger="haejwo.telemetry")
    with instance.span("job.execute") as span:
        instance.job_result(
            SimpleNamespace(engine=engine),
            {**job, "attempt_id": attempt["id"]},
            span,
            monotonic(),
        )
    events = [json.loads(record.message) for record in caplog.records]
    assert any(
        event["event"] == "job.execute"
        and event["outcome"] == "failed"
        and event["job_id"] == job["id"]
        for event in events
    )
    measurements = {
        metric.name: metric
        for resource in metrics.get_metrics_data().resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
    }
    queue_wait = measurements["haejwo.job.queue.wait"].data.data_points
    assert queue_wait[0].sum == 7000
    assert spans.get_finished_spans()[0].attributes["job.status"] == "failed"
    engine.dispose()
