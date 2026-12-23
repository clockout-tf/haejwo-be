"""Content-free product events and explicit OpenTelemetry spans.

No request target, arbitrary headers, SQL text, exception repr or provider
payload enters the exporter. Long-term minimum audit remains in the DB.
"""

from __future__ import annotations

import json
import logging
import re
import sys
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from datetime import datetime, timezone
from functools import cache
from time import monotonic
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from starlette.types import ASGIApp, Message, Receive, Scope, Send

if TYPE_CHECKING:
    from opentelemetry.sdk.metrics.export import MetricReader
    from opentelemetry.sdk.trace.export import SpanExporter
    from opentelemetry.trace import Span
    from sqlalchemy.engine import Connection, Engine, ExecutionContext
    from sqlalchemy.engine.interfaces import DBAPICursor, ExceptionContext

    from app.bootstrap import Runtime
    from app.core.config import Config

_JOB_BUCKETS_MS = (
    0,
    5,
    10,
    25,
    50,
    75,
    100,
    250,
    500,
    750,
    1000,
    2500,
    5000,
    7500,
    10000,
    15000,
    30000,
    60000,
    120000,
    180000,
    300000,
    450000,
    600000,
)

_request_id = ContextVar("haejwo_request_id", default=None)
_logger = logging.getLogger("haejwo.telemetry")
_TRACEPARENT = re.compile(r"00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})\Z")


def request_id() -> str:
    return _request_id.get() or str(uuid4())


def uuid_value(value: object) -> str | None:
    try:
        return str(UUID(str(value))) if value else None
    except ValueError, TypeError, AttributeError:
        return None


def traceparent(value: object) -> str | None:
    match = _TRACEPARENT.fullmatch(value or "") if isinstance(value, str) else None
    return value if match and int(match[1], 16) and int(match[2], 16) else None


def current_traceparent() -> str | None:
    try:
        from opentelemetry.trace.propagation.tracecontext import (
            TraceContextTextMapPropagator,
        )

        carrier = {}
        TraceContextTextMapPropagator().inject(carrier)
        return traceparent(carrier.get("traceparent"))
    except ImportError:
        return None


@cache
def _allowed_error_codes() -> frozenset[str]:
    from app.core.contracts import CONTRACT

    return frozenset(CONTRACT["x-error-catalog"]) | {"INTERNAL_ERROR"}


def job_context() -> dict[str, str | None]:
    return {"request_id": _request_id.get(), "traceparent": current_traceparent()}


@contextmanager
def correlate(value: object = None) -> Iterator[str]:
    token = _request_id.set(uuid_value(value) or str(uuid4()))
    try:
        yield _request_id.get()
    finally:
        _request_id.reset(token)


class Telemetry:
    def __init__(
        self,
        config: Config,
        *,
        span_exporter: SpanExporter | None = None,
        metric_reader: MetricReader | None = None,
    ) -> None:
        self.environment = (
            config.app_env
            if config.app_env in {"test", "development", "staging", "production"}
            else "other"
        )
        self.tracer = self.meter = self.tracer_provider = self.meter_provider = None
        self.instruments = {}
        if self.environment != "test" and not any(
            getattr(handler, "_haejwo_json", False) for handler in _logger.handlers
        ):
            handler = logging.StreamHandler(sys.stdout)
            handler._haejwo_json = True
            handler.setFormatter(logging.Formatter("%(message)s"))
            _logger.addHandler(handler)
            _logger.setLevel(logging.INFO)
            _logger.propagate = False
        if not (config.otel_exporter_otlp_endpoint or span_exporter or metric_reader):
            return
        try:
            from opentelemetry.sdk.metrics import MeterProvider
            from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
            from opentelemetry.sdk.metrics.view import (
                ExplicitBucketHistogramAggregation,
                View,
            )
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import (
                BatchSpanProcessor,
                SimpleSpanProcessor,
            )

            resource = Resource(
                {
                    "service.name": "haejwo-backend",
                    "service.instance.id": str(uuid4()),
                    "service.version": "0.1.0",
                    "deployment.environment.name": self.environment,
                }
            )
            self.tracer_provider = TracerProvider(
                resource=resource, shutdown_on_exit=False
            )
            if (
                span_exporter is None
                and config.otel_exporter_otlp_endpoint
                and config.otel_traces_exporter != "none"
            ):
                from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
                    OTLPSpanExporter,
                )

                span_exporter = OTLPSpanExporter(
                    endpoint=config.otel_exporter_otlp_endpoint.rstrip("/")
                    + "/v1/traces",
                    timeout=5,
                )
                self.tracer_provider.add_span_processor(
                    BatchSpanProcessor(span_exporter)
                )
            elif span_exporter is not None:
                self.tracer_provider.add_span_processor(
                    SimpleSpanProcessor(span_exporter)
                )
            if metric_reader is None and config.otel_exporter_otlp_endpoint:
                from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
                    OTLPMetricExporter,
                )

                metric_reader = PeriodicExportingMetricReader(
                    OTLPMetricExporter(
                        endpoint=config.otel_exporter_otlp_endpoint.rstrip("/")
                        + "/v1/metrics",
                        timeout=5,
                    )
                )
            self.meter_provider = MeterProvider(
                resource=resource,
                views=[
                    View(
                        instrument_name=name,
                        aggregation=ExplicitBucketHistogramAggregation(
                            boundaries=_JOB_BUCKETS_MS
                        ),
                    )
                    for name in ("haejwo.job.duration", "haejwo.job.queue.wait")
                ],
                metric_readers=[metric_reader] if metric_reader else [],
                shutdown_on_exit=False,
            )
            self.tracer = self.tracer_provider.get_tracer("haejwo")
            self.meter = self.meter_provider.get_meter("haejwo")
            for kind in ("http", "job", "dispatch", "db", "redis", "provider"):
                self.instruments[kind] = (
                    self.meter.create_counter(f"haejwo.{kind}.count"),
                    self.meter.create_histogram(f"haejwo.{kind}.duration", unit="ms"),
                )
            for name in ("audio", "duration"):
                self.instruments[name] = self.meter.create_counter(
                    f"haejwo.stt.{name}", unit="ms"
                )
            self.instruments["queue.wait"] = self.meter.create_histogram(
                "haejwo.job.queue.wait", unit="ms"
            )
            self.instruments["ai.tokens"] = self.meter.create_counter(
                "haejwo.ai.tokens"
            )
            self.instruments["ai.cost"] = self.meter.create_counter(
                "haejwo.ai.cost", unit="microUSD"
            )
        except Exception:
            # Optional monitoring must not change the business result. No SDK
            # exception or collector URL is printed.
            self.tracer = self.meter = None
            _logger.warning(
                '{"event":"telemetry.setup.failed","outcome":"unavailable"}'
            )

    def record_stt(self, device: str, audio_ms: int, elapsed_ms: float) -> None:
        try:
            if self.meter is not None:
                for key, value in (("audio", audio_ms), ("duration", elapsed_ms)):
                    self.instruments[key].add(value, {"device": device})
        except Exception:
            _logger.warning('{"event":"telemetry.stt.failed"}')

    def observe_backlog(self, engine: Engine) -> None:
        if self.meter is None:
            return
        try:
            from app.platform.observability.backlog import register_backlog

            register_backlog(self.meter, engine)
        except Exception:
            _logger.warning('{"event":"telemetry.backlog.failed"}')

    def shutdown(self) -> None:
        for provider in (self.tracer_provider, self.meter_provider):
            if provider is not None:
                try:
                    provider.shutdown()
                except Exception:
                    pass

    def span(
        self, name: str, parent: str | None = None
    ) -> AbstractContextManager[Span | None]:
        if self.tracer is None:
            return nullcontext(None)
        from opentelemetry.context import Context
        from opentelemetry.trace.propagation.tracecontext import (
            TraceContextTextMapPropagator,
        )

        validated_parent = traceparent(parent)
        context = (
            TraceContextTextMapPropagator().extract(
                {"traceparent": validated_parent}, context=Context()
            )
            if validated_parent
            else Context()
        )
        return self.tracer.start_as_current_span(
            name, context=context, record_exception=False, set_status_on_exception=False
        )

    @contextmanager
    def boundary(self, kind: str, operation: str) -> Iterator[None]:
        # Fixed call-site labels only. Never pass URL, SDK parameters or results.
        started = monotonic()
        outcome = "completed"
        context = current_traceparent()
        with self.span(f"{kind}.{operation}", context) as span:
            try:
                yield
            except BaseException:
                outcome = "failed"
                raise
            finally:
                self.finish_boundary(span, kind, operation, outcome, started)

    def finish_boundary(
        self,
        span: Span | None,
        kind: str,
        operation: str,
        outcome: str,
        started: float,
    ) -> None:
        try:
            attributes = {"operation": operation, "outcome": outcome}
            if span is not None:
                span.set_attributes(attributes)
            self.measure(kind, round((monotonic() - started) * 1000), attributes)
        except Exception:
            pass

    def call(
        self,
        kind: str,
        operation: str,
        function: Callable[..., object],
        *args: object,
        **kwargs: object,
    ) -> object:
        with self.boundary(kind, operation):
            return function(*args, **kwargs)

    def event(self, category: str, event: str, outcome: str, **fields: object) -> None:
        # All free strings are forbidden, except the fixed catalogs below.
        from app.core.contracts import CONTRACT
        from app.modules.workflow import JOB_LIMITS

        operations = {
            op["operationId"]
            for methods in CONTRACT["paths"].values()
            for op in methods.values()
            if isinstance(op, dict) and "operationId" in op
        }
        allowed = {
            "operation": operations | {"testSession", "unmatched"},
            "job_kind": set(JOB_LIMITS),
            "outcome": {
                "succeeded",
                "accepted",
                "failed",
                "unknown",
                "blocked",
                "cancelled",
                "retry_wait",
                "pending",
                "running",
                "denied",
                "unavailable",
                "completed",
                "suppressed",
                "skipped",
                "inaccessible",
                "purged",
                "waiting",
                "not_started",
            },
            "category": {"access", "security", "application", "audit"},
            "event": {
                "http.request",
                "http.denied",
                "http.mutation",
                "lookup.request",
                "job.execute",
                "job.dispatch",
            },
            "error_code": _allowed_error_codes(),
            "external_result": {
                "not_applicable",
                "not_started",
                "accepted",
                "confirmed_failure",
                "unknown",
            },
        }
        if category not in allowed["category"] or event not in allowed["event"]:
            return
        data = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "service": "haejwo-backend",
            "environment": self.environment,
            "service_version": "0.1.0",
            "category": category,
            "event": event,
            "message": event,
            "outcome": outcome if outcome in allowed["outcome"] else "unavailable",
            "request_id": request_id(),
        }
        for key, value in fields.items():
            if key in {"job_id", "workflow_id", "attempt_id"} and uuid_value(value):
                data[key] = uuid_value(value)
            elif (
                key in {"status", "duration_ms", "attempt"}
                and type(value) is int
                and 0 <= value <= 10**12
            ):
                data[key] = value
            elif key in allowed and isinstance(value, str) and value in allowed[key]:
                data[key] = value
        trace = current_traceparent()
        if trace:
            _, data["trace_id"], data["span_id"], _ = trace.split("-")
        level = (
            logging.WARNING
            if outcome in {"failed", "denied", "unknown", "blocked", "unavailable"}
            else logging.INFO
        )
        data["level"] = logging.getLevelName(level)
        _logger.log(level, json.dumps(data, ensure_ascii=True, separators=(",", ":")))

    def measure(
        self, kind: str, elapsed: int, attributes: Mapping[str, str | int]
    ) -> None:
        try:
            instruments = self.instruments.get(kind)
            if instruments:
                count, duration = instruments
                count.add(1, attributes)
                duration.record(elapsed, attributes)
        except Exception:
            pass

    def job_result(
        self,
        runtime: Runtime,
        job: Mapping[str, object],
        span: Span | None,
        started: float,
    ) -> None:
        # Read committed outcome: a returned True is not equivalent to an
        # external provider acceptance, and blocked PC jobs are not successes.
        try:
            from app.platform.database.store import UnitOfWork

            with runtime.engine.connect() as conn:
                u = UnitOfWork(conn)
                current = u.one("jobs", id=job["id"], live=False)
                attempt = u.one("job_attempts", id=job["attempt_id"], live=False)
            status = (
                current["status"] if current and current["status"] else "unavailable"
            )
            info = current.get("error_info") or {} if current else {}
            elapsed = round((monotonic() - started) * 1000)
            attributes = {"job.kind": job["kind"], "job.status": status}
            self.measure("job", elapsed, attributes)
            if span:
                span.set_attributes(
                    {**attributes, "job.id": job["id"], "request.id": request_id()}
                )
            if self.meter is not None and attempt:
                self.instruments["queue.wait"].record(
                    max(
                        0,
                        (attempt["started_at"] - job["created_at"]).total_seconds()
                        * 1000,
                    ),
                    {"job.kind": job["kind"]},
                )
                if attempt.get("usage_state") == "confirmed":
                    for direction in ("input", "output"):
                        self.instruments["ai.tokens"].add(
                            attempt[f"actual_{direction}_tokens"],
                            {"job.kind": job["kind"], "direction": direction},
                        )
                    self.instruments["ai.cost"].add(
                        attempt["actual_cost_microusd"], {"job.kind": job["kind"]}
                    )
            self.event(
                "application",
                "job.execute",
                status,
                job_id=job["id"],
                workflow_id=job["workflow_id"],
                job_kind=job["kind"],
                attempt_id=job["attempt_id"],
                attempt=job["attempt_count"],
                duration_ms=elapsed,
                error_code=info.get("code"),
                external_result=info.get("external_result"),
            )
        except Exception:
            # Observability does not change or retry any business effect.
            pass


def bind_database_observability(
    engine: Engine, get_telemetry: Callable[[], Telemetry]
) -> None:
    """SQLAlchemy events with no SQL, bind values, URLs or exception recording."""
    from sqlalchemy import event

    @event.listens_for(engine, "before_cursor_execute")
    def before(
        conn: Connection,
        cursor: DBAPICursor,
        statement: str,
        parameters: object,
        context: ExecutionContext,
        executemany: bool,
    ) -> None:
        try:
            telemetry = get_telemetry()
            if telemetry.tracer is not None or telemetry.meter is not None:
                span = (
                    telemetry.tracer.start_span("db.query")
                    if telemetry.tracer
                    else None
                )
                context._haejwo_boundary = (telemetry, span, monotonic())
        except Exception:
            pass

    def finish(context: ExecutionContext | None, outcome: str) -> None:
        if context is None:
            return
        observation = getattr(context, "_haejwo_boundary", None)
        if observation is None:
            return
        telemetry, span, started = observation
        context._haejwo_boundary = None
        try:
            telemetry.finish_boundary(span, "db", "query", outcome, started)
        finally:
            if span is not None:
                try:
                    span.end()
                except Exception:
                    pass

    @event.listens_for(engine, "after_cursor_execute")
    def after(
        conn: Connection,
        cursor: DBAPICursor,
        statement: str,
        parameters: object,
        context: ExecutionContext,
        executemany: bool,
    ) -> None:
        finish(context, "completed")

    @event.listens_for(engine, "handle_error")
    def error(context: ExceptionContext) -> None:
        finish(context.execution_context, "failed")


class AccessTelemetry:
    def __init__(self, app: ASGIApp, *, runtime: Callable[[], Runtime]) -> None:
        self.app, self.runtime = app, runtime

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        from starlette.responses import JSONResponse

        from app.core.exceptions import AppError

        telemetry = self.runtime().telemetry
        started = monotonic()
        status = 500
        begun = False
        finished = False
        failed = False
        with correlate() as identifier, telemetry.span("http.request") as span:

            async def capture(message: Message) -> None:
                nonlocal status, begun, finished
                if message["type"] == "http.response.start":
                    begun = True
                    status = message["status"]
                    message["headers"] = [
                        (key, value)
                        for key, value in message.get("headers", [])
                        if key.lower() != b"x-request-id"
                    ] + [(b"x-request-id", identifier.encode())]
                elif message["type"] == "http.response.body" and not message.get(
                    "more_body", False
                ):
                    finished = True
                await send(message)

            try:
                await self.app(scope, receive, capture)
            except Exception:
                failed = True
                if not begun:
                    error = AppError("INTERNAL_ERROR", 500, owner="backend")
                    scope["haejwo_error_code"] = error.info["code"]
                    response = JSONResponse(
                        {"error": error.info},
                        status_code=500,
                        headers={"Cache-Control": "no-store"},
                    )
                    await response(scope, receive, capture)
                elif not finished:
                    # Once a stream has started, no replacement success/error
                    # envelope is possible. Close it without leaking traceback.
                    status = 500
                    await send(
                        {"type": "http.response.body", "body": b"", "more_body": False}
                    )
            finally:
                op = scope.get("haejwo_operation", "unmatched")
                elapsed = round((monotonic() - started) * 1000)
                outcome = "failed" if failed or status >= 400 else "completed"
                fields = {
                    "operation": op,
                    "status": status,
                    "duration_ms": elapsed,
                    "error_code": scope.get("haejwo_error_code"),
                }
                error_code = scope.get("haejwo_error_code")
                metric_error_code = (
                    error_code
                    if isinstance(error_code, str)
                    and error_code in _allowed_error_codes()
                    else "none"
                )
                if span:
                    span.set_attributes(
                        {
                            "http.operation": op,
                            "http.response.status_code": status,
                            "http.outcome": outcome,
                            "request.id": identifier,
                        }
                    )
                telemetry.measure(
                    "http",
                    elapsed,
                    {
                        "operation": op,
                        "status": status,
                        "outcome": outcome,
                        "error_code": metric_error_code,
                    },
                )
                telemetry.event("access", "http.request", outcome, **fields)
                if status in {401, 403, 404, 413, 422}:
                    telemetry.event("security", "http.denied", "denied", **fields)
                if (
                    scope.get("method") not in {"GET", "HEAD", "OPTIONS"}
                    and op != "unmatched"
                ):
                    telemetry.event("audit", "http.mutation", outcome, **fields)
