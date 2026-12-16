import json
import logging
from datetime import timedelta
from time import monotonic
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from redis.exceptions import RedisError
from starlette.applications import Starlette
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from app.bootstrap import Runtime
from app.core.config import Config
from app.core.exceptions import AppError
from app.main import create_app
from app.modules.auth.service import csrf, issue_session
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from app.platform.lookup_admission import LookupAdmission
from app.platform.observability import (
    AccessTelemetry,
    Telemetry,
    correlate,
    current_traceparent,
    job_context,
)
from app.workers.engine import execute
from scripts.seed import seed
from tests.fixtures.pdf_fonts import pdf_font_paths
from tests.fixtures.template_assets import seed_template_assets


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


@pytest.mark.asyncio
async def test_검색제한_관측은_허용거부장애를_남기고_검색어와사용자ID를_제외한다(
    telemetry, caplog
):
    instance, _, metrics = telemetry
    user_id = str(uuid4())
    search_term = "private-search-nickname"

    class RedisResponses:
        def __init__(self):
            self.results = [
                ["admitted", 0],
                ["limited", 4],
                RedisError(search_term),
            ]

        async def eval(self, *_args):
            result = self.results.pop(0)
            if isinstance(result, Exception):
                raise result
            return result

        async def aclose(self):
            return None

    admission = LookupAdmission(RedisResponses(), instance, 1, 100)
    caplog.set_level(logging.INFO, logger="haejwo.telemetry")
    try:
        allowed = await admission.admit(user_id, "lookupReviewer")
        denied = await admission.admit(user_id, "lookupReviewer")
        with pytest.raises(RedisError):
            await admission.admit(user_id, "lookupReviewer")
    finally:
        await admission.close()

    assert allowed.allowed is True
    assert denied.allowed is False
    assert denied.retry_after_seconds == 4
    events = [
        json.loads(record.message)
        for record in caplog.records
        if '"lookup.request"' in record.message
    ]
    assert [event["outcome"] for event in events] == [
        "accepted",
        "denied",
        "unavailable",
    ]
    assert all(event["operation"] == "lookupReviewer" for event in events)
    assert search_term not in caplog.text
    assert user_id not in caplog.text

    data_points = {
        metric.name: metric
        for resource in metrics.get_metrics_data().resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
    }["haejwo.redis.count"].data.data_points
    assert len(data_points) == 3
    assert all(
        set(point.attributes) == {"operation", "outcome"}
        and point.attributes["operation"] == "lookupReviewer"
        for point in data_points
    )


def test_오류_응답_완료_후_본문을_다시_보내지_않는다():
    async def fail(request):
        raise RuntimeError("error")

    app = Starlette(routes=[Route("/failure", fail)])
    instance = Telemetry(Config(_env_file=None, app_env="test"))
    wrapped = AccessTelemetry(app, runtime=lambda: SimpleNamespace(telemetry=instance))

    response = TestClient(wrapped).get("/failure")

    assert response.status_code == 500
    assert UUID(response.headers["x-request-id"])


def test_응답_완료_후_내부_오류는_실패로_집계한다(telemetry, caplog):
    instance, spans, metrics = telemetry

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})
        raise RuntimeError("내부 오류")

    wrapped = AccessTelemetry(app, runtime=lambda: SimpleNamespace(telemetry=instance))
    caplog.set_level(logging.INFO, logger="haejwo.telemetry")
    response = TestClient(wrapped).get("/completed-before-error")
    assert response.status_code == 200
    event = next(
        json.loads(r.message) for r in caplog.records if '"http.request"' in r.message
    )
    assert event["outcome"] == "failed"
    span = spans.get_finished_spans()[0]
    assert span.attributes["http.outcome"] == "failed"
    measurements = {
        metric.name: metric
        for resource in metrics.get_metrics_data().resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
    }
    points = measurements["haejwo.http.count"].data.data_points
    assert points[0].attributes["outcome"] == "failed"


def test_http_메트릭에_고정오류코드만포함하고_request_id는제외한다(telemetry, caplog):
    instance, _, metrics = telemetry

    async def successful(request):
        return Response("ok")

    async def denied(request):
        raise AppError("ACCESS_DENIED", 403)

    async def unknown_error_code(request):
        request.scope["haejwo_error_code"] = "private-error-value"
        return Response("failed", status_code=500)

    async def handle_app_error(request, error):
        request.scope["haejwo_error_code"] = error.info["code"]
        return JSONResponse({"error": error.info}, status_code=error.status)

    app = Starlette(
        routes=[
            Route("/ok", successful),
            Route("/denied", denied),
            Route("/unknown", unknown_error_code),
        ],
        exception_handlers={AppError: handle_app_error},
    )
    wrapped = AccessTelemetry(app, runtime=lambda: SimpleNamespace(telemetry=instance))
    client = TestClient(wrapped)
    caplog.set_level(logging.INFO, logger="haejwo.telemetry")

    assert client.get("/ok").status_code == 200
    assert client.get("/denied").status_code == 403
    assert client.get("/unknown").status_code == 500

    http_metrics = {
        metric.name: metric
        for resource in metrics.get_metrics_data().resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
        if metric.name in {"haejwo.http.count", "haejwo.http.duration"}
    }
    assert set(http_metrics) == {"haejwo.http.count", "haejwo.http.duration"}
    for metric in http_metrics.values():
        points = metric.data.data_points
        assert {point.attributes["error_code"] for point in points} == {
            "none",
            "ACCESS_DENIED",
        }
        assert {
            (
                point.attributes["status"],
                point.attributes["outcome"],
                point.attributes["error_code"],
            )
            for point in points
        } == {
            (200, "completed", "none"),
            (403, "failed", "ACCESS_DENIED"),
            (500, "failed", "none"),
        }
        assert all(
            set(point.attributes) == {"operation", "status", "outcome", "error_code"}
            for point in points
        )
    assert "private-error-value" not in repr(metrics.get_metrics_data())
    assert "private-error-value" not in caplog.text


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


def test_api에서_등록한_작업의_추적이_실제_워커까지_이어진다(
    telemetry, postgres_database_url, tmp_path, caplog
):
    instance, spans, metrics = telemetry
    regular, bold = pdf_font_paths()
    config = Config(
        _env_file=None,
        app_env="test",
        use_test_adapters=True,
        database_url=postgres_database_url,
        document_index_backend="memory",
        storage_dir=tmp_path,
        session_secret="test-secret",
        origin="http://testserver",
        cookie_secure=False,
        pdf_font_regular=regular,
        pdf_font_bold=bold,
    )
    runtime = Runtime(config)
    runtime.telemetry = instance
    metadata.create_all(runtime.engine)
    seeded = seed(runtime.engine)

    async def fail_for_observability():
        raise RuntimeError("internal test failure")

    owner = seeded["author"]
    document_body = "내부 문서 내용 비밀값 DOC-BODY-741"
    sql_parameter = "실제 SQL 바인드 비밀값 SQL-BIND-852"
    external_argument = "외부 호출 인자 비밀값 PROVIDER-ARG-963"
    external_response = "외부 호출 응답 비밀값 PROVIDER-RESULT-174"
    with instance.span("db.input"):
        with runtime.engine.connect() as connection:
            assert (
                connection.execute(
                    sa.text("SELECT :sensitive_value"),
                    {"sensitive_value": sql_parameter},
                ).scalar_one()
                == sql_parameter
            )
    assert instance.call(
        "provider",
        "fixture",
        lambda value, **kwargs: (value, kwargs["result"]),
        external_argument,
        result=external_response,
    ) == (external_argument, external_response)
    workflow_id, run_id, report_id, revision_id = (str(uuid4()) for _ in range(4))
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        template_id = seed_template_assets(u, runtime.storage, seeded["template"])
        u.add("workflows", id=workflow_id, owner_id=owner, start_key=str(uuid4()))
        u.add(
            "workflow_runs",
            id=run_id,
            workflow_id=workflow_id,
            owner_id=owner,
            kind="manual",
            status="editing",
            template_id=template_id,
            settings_snapshot={},
            period_start=u.timestamp - timedelta(days=1),
            period_end=u.timestamp,
            state_version=1,
        )
        u.add(
            "reports",
            id=report_id,
            workflow_id=workflow_id,
            owner_id=owner,
            latest_revision_id=None,
            known_max_version=1,
            state_version=1,
        )
        u.add(
            "report_revisions",
            id=revision_id,
            owner_id=owner,
            workflow_id=workflow_id,
            report_id=report_id,
            run_id=run_id,
            version_no=1,
            title="테스트",
            template_id=template_id,
            body={
                "sections": [
                    {
                        "id": "summary",
                        "order": 1,
                        "title": "내부 문서",
                        "text": document_body,
                        "source_refs": [],
                        "tables": [],
                    }
                ],
                "followups": [],
            },
            source_refs=[],
            delivery_config={
                "recipients": [],
                "attachment_ref_ids": [],
                "output_format": "pdf",
                "output_source_ids": [],
            },
            created_by=owner,
        )
        u.change("reports", {"id": report_id}, latest_revision_id=revision_id)
        session = issue_session(u, owner)

    app = create_app(config)
    app.add_api_route(
        "/api/v1/test-observability-failure",
        fail_for_observability,
        methods=["GET"],
    )
    app.router.routes.insert(0, app.router.routes.pop())
    app.state.runtime = runtime
    client = TestClient(app)
    client.cookies.set("haejwo_session", session)
    caplog.set_level(logging.INFO, logger="haejwo.telemetry")
    response = client.post(
        f"/api/v1/report-revisions/{revision_id}/outputs",
        headers={
            "Origin": "http://testserver",
            "X-CSRF-Token": csrf(config.session_secret, session),
            "Idempotency-Key": "observability-output",
        },
        json={"expected_revision_id": revision_id},
    )
    assert response.status_code == 202, response.text
    job_id = response.json()["data"]["job_id"]
    with runtime.engine.begin() as connection:
        job = UnitOfWork(connection).get("jobs", job_id)
    assert job["request_id"] == response.headers["x-request-id"]
    assert execute(runtime, job_id)
    assert client.get("/api/v1/test-observability-failure").status_code == 500
    finished = spans.get_finished_spans()
    request = next(span for span in finished if span.name == "http.request")
    worker = next(span for span in finished if span.name == "job.execute")
    assert request.context.trace_id == worker.context.trace_id
    assert worker.parent.span_id == request.context.span_id
    assert worker.attributes["request.id"] == response.headers["x-request-id"]
    http_metrics = {
        metric.name: metric
        for resource in metrics.get_metrics_data().resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
        if metric.name == "haejwo.http.count"
    }
    assert any(
        point.attributes["error_code"] == "INTERNAL_ERROR"
        and "request_id" not in point.attributes
        for metric in http_metrics.values()
        for point in metric.data.data_points
    )
    exported = "\n".join(
        [
            caplog.text,
            *(repr(span.attributes) + repr(span.events) for span in finished),
            repr(metrics.get_metrics_data()),
        ]
    )
    assert all(
        value not in exported
        for value in (
            document_body,
            sql_parameter,
            external_argument,
            external_response,
        )
    )
    runtime.engine.dispose()
