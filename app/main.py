import asyncio
import hmac
import json
import logging
import re
import secrets
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any
from uuid import UUID

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse, Response, StreamingResponse
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.formparsers import MultiPartException, MultiPartParser

from app.bootstrap import COMMAND_KEY, Runtime
from app.core.config import Config
from app.core.contracts import CONTRACT, digest, dto, resolve, validate
from app.core.exceptions import AppError, require
from app.modules.auth import oauth
from app.modules.auth import service as auth
from app.modules.auth.service import (
    authenticate,
    csrf,
    issue_session,
    revoke_session,
    touch_session,
)
from app.modules.auth.service import token_digest as token_digest
from app.modules.delivery import service as delivery
from app.modules.document import service as document
from app.modules.evidence import service as evidence
from app.modules.lifecycle import deletion
from app.modules.lifecycle import service as lifecycle
from app.modules.reminder import service as reminder
from app.modules.report import service as report
from app.modules.review import service as review
from app.modules.service_ops import service as service_ops
from app.modules.settings import service as settings
from app.modules.transcription import service as transcription
from app.modules.workflow import pc
from app.modules.workflow import service as workflow
from app.platform.database.commands import record_command, remove_expired_command
from app.platform.database.store import UnitOfWork, now, run_db_transaction
from app.platform.database.store import uid as uid
from app.platform.observability import AccessTelemetry, request_id, uuid_value
from app.platform.storage.files import (
    fetch_refs,
    file_access,
    prepare_object,
    read_snapshot,
    ref_snapshot,
    sha,
    validate_stage,
)
from app.use_cases import (
    delivery_flow,
    input_flow,
    pc_flow,
    review_flow,
    settings_flow,
    workflow_flow,
)

MODULES = [
    pc_flow,
    input_flow,
    workflow_flow,
    delivery_flow,
    settings_flow,
    review_flow,
    pc,
    deletion,
    auth,
    oauth,
    settings,
    workflow,
    document,
    transcription,
    report,
    review,
    delivery,
    evidence,
    reminder,
    lifecycle,
    service_ops,
]
OPERATIONS = {
    key: value for module in MODULES for key, value in module.OPERATIONS.items()
}
PUBLIC = {"startGoogleLogin", "completeGoogleLogin", "getHealth"}
NO_KEY = PUBLIC | {
    "logout",
    "heartbeatDevice",
    "heartbeatEdit",
    "exportTeamBackup",
    "lookupOpsUser",
}
MAX_JSON_BYTES = 2_000_000
MAX_MULTIPART_BYTES = 51_000_000


class MultipartLimit(MultiPartException):
    pass


async def bounded_stream(request: Request, limit: int, *, multipart: bool = False):
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            if multipart:
                raise MultipartLimit("request too large")
            raise AppError("FILE_SIZE_LIMIT", 413)
        yield chunk


def command_digest(body: Any, path: dict[str, Any], query: dict[str, Any]) -> str:
    def canonical(value):
        return (
            {"sha256": sha(value), "size": len(value)}
            if isinstance(value, bytes)
            else value
        )

    normalized = (
        {k: canonical(v) for k, v in body.items()}
        if isinstance(body, dict)
        else canonical(body)
    )
    return digest(
        {
            "body": normalized,
            "path": path,
            "query": {
                key: value for key, value in query.items() if not key.startswith("_")
            },
        }
    )


def counts_as_activity(
    u: UnitOfWork, op: str, body: dict[str, Any], path: dict[str, Any]
) -> bool:
    """자동 PC 수집·heartbeat는 사용자의 직접 활동이 아니다."""
    if op in {
        "heartbeatDevice",
        "heartbeatEdit",
        "claimPcCommand",
        "submitPcResult",
        "logout",
    }:
        return False
    if op == "reserveUpload":
        return body["purpose"] != "pc_result"
    if op in {"uploadContent", "releaseUpload"}:
        reservation = u.one("upload_reservations", id=path["upload_id"], live=False)
        return bool(reservation and reservation["purpose"] != "pc_result")
    return True


def authenticate_request(
    u: UnitOfWork, cookie: str | None, expected_user: str | None
) -> dict[str, Any]:
    user = authenticate(u, cookie)
    require(
        expected_user is None or expected_user == user["id"],
        "SESSION_EXPIRED",
        401,
        "다른 계정으로 전환되었습니다. 다시 로그인하세요.",
    )
    return user


def dashboard(
    u: UnitOfWork,
    a: str,
    b: dict[str, Any],
    p: dict[str, Any],
    q: dict[str, Any],
    app: Runtime,
) -> dict[str, Any]:
    slot = u.one("active_slots", owner_id=a)
    return {
        "active_run": workflow.run_dto(u, run)
        if (run := u.one("workflow_runs", id=slot["run_id"]) if slot else None)
        else None,
        "checklist": [
            reminder.request_dto(u, r)
            for r in u.rows("requests", target_user_id=a, status="open")
        ],
        "review_pending": review.list_reviews(u, a, b, p, {}, app)["items"],
        "defaults": settings.settings(u, a)["defaults"],
        "templates": [
            dto("Template", r, title=r["schema"].get("title", r["template_key"]))
            for r in u.rows("report_templates", enabled=True)
        ],
    }


def sync(
    u: UnitOfWork,
    a: str,
    b: dict[str, Any],
    p: dict[str, Any],
    q: dict[str, Any],
    app: Runtime,
) -> dict[str, Any]:
    d = dashboard(u, a, b, p, q, app)
    return {
        "state_version": u.get("users", a)["state_version"],
        "server_time": u.timestamp,
        "active_run": d["active_run"],
        "requests": d["checklist"],
        "review_pending": d["review_pending"],
        "pending_pc_commands": pc.pending_commands(u, a),
    }


def health(
    u: UnitOfWork,
    a: str,
    b: dict[str, Any],
    p: dict[str, Any],
    q: dict[str, Any],
    app: Runtime,
) -> dict[str, str]:
    u.connection.execute(text("SELECT 1"))
    return {"status": "ok"}


OPERATIONS.update({"getDashboard": dashboard, "getSync": sync, "getHealth": health})


def create_app(config: Config | None = None) -> FastAPI:
    config = config or Config()

    @asynccontextmanager
    async def lifespan(app):
        if not hasattr(app.state, "runtime"):
            app.state.runtime = Runtime(config)
        yield
        app.state.runtime.telemetry.shutdown()
        app.state.runtime.engine.dispose()

    app = FastAPI(
        title="해줘 backend",
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/docs",
        openapi_url="/openapi.json",
    )

    def runtime():
        return app.state.runtime

    app.add_middleware(AccessTelemetry, runtime=runtime)

    def audit_backup_failure(request, status):
        if request.scope.get("haejwo_operation") != "exportTeamBackup":
            return
        with runtime().engine.begin() as conn:
            u = UnitOfWork(conn)
            actor = request.scope.get("haejwo_actor_id")
            if actor and not u.one("users", id=actor):
                actor = None
            org_id = uuid_value(request.path_params.get("org_id"))
            target_kind, org_id = auth.service_audit_target(
                u, "team" if org_id else None, org_id
            )
            u.add(
                "service_operator_audit_events",
                actor_id=actor,
                actor_kind="user" if actor else "unauthenticated",
                action="team_backup_export",
                target_kind=target_kind,
                target_id=org_id,
                request_id=request_id(),
                outcome="failed" if status >= 500 else "denied",
            )

    def audit_ops_failure(request: Request, status: int) -> None:
        operation = request.scope.get("haejwo_operation")
        if operation not in service_ops.AUDIT_ACTIONS:
            return
        with runtime().engine.begin() as conn:
            u = UnitOfWork(conn)
            actor = request.scope.get("haejwo_actor_id")
            if actor and not u.one("users", id=actor):
                actor = None
            grant = auth.service_operator_grant(u, actor) if actor else None
            actor_kind = (
                "operator"
                if grant is not None and grant["revoked_at"] is None
                else "user"
                if actor
                else "unauthenticated"
            )
            path, query = request.path_params, request.query_params
            target_kind, target_id = None, None
            for key, kind in (("org_id", "team"), ("user_id", "user")):
                raw = path.get(key) or query.get(key)
                parsed = uuid_value(raw) if raw else None
                if parsed:
                    target_kind, target_id = kind, parsed
                    break
            target_kind, target_id = auth.service_audit_target(
                u, target_kind, target_id
            )
            u.add(
                "service_operator_audit_events",
                actor_id=actor,
                actor_kind=actor_kind,
                action=service_ops.AUDIT_ACTIONS[operation],
                target_kind=target_kind,
                target_id=target_id,
                request_id=request.scope.get("haejwo_request_id") or request_id(),
                outcome="denied" if status < 500 else "failed",
                created_at=u.timestamp,
                expires_at=u.timestamp + timedelta(days=90),
            )

    @app.exception_handler(AppError)
    async def app_error(request, exc):
        try:
            await run_in_threadpool(audit_backup_failure, request, exc.status)
            await run_in_threadpool(audit_ops_failure, request, exc.status)
        except Exception:
            exc = AppError("INTERNAL_ERROR", 500, owner="backend")
        request.scope["haejwo_error_code"] = exc.info["code"]
        return JSONResponse(
            {"error": exc.info},
            status_code=exc.status,
            headers={"Cache-Control": "no-store"},
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request, exc):
        if exc.status_code == 404 and request.url.path.startswith("/api/v1/"):
            return await app_error(
                request, AppError("RESOURCE_NOT_FOUND", 404, "대상을 찾을 수 없습니다.")
            )
        return await http_exception_handler(request, exc)

    @app.exception_handler(Exception)
    async def generic_error(request, exc):
        logging.getLogger("haejwo").error(
            "request failed exception=%s", type(exc).__name__
        )
        e = AppError("INTERNAL_ERROR", 500, owner="backend")
        try:
            await run_in_threadpool(audit_backup_failure, request, 500)
            await run_in_threadpool(audit_ops_failure, request, 500)
        except Exception:
            logging.getLogger("haejwo").error("team backup audit failed")
        return JSONResponse(
            {"error": e.info}, status_code=500, headers={"Cache-Control": "no-store"}
        )

    def dispatch(request, op, body, path, query, status, success_schema):
        rt = runtime()
        cookie = request.cookies.get("haejwo_session")
        expected_user = request.headers.get("X-Haejwo-User")
        method = request.method
        is_mutation = method not in {"GET", "HEAD"}
        _actor = None
        req_id = request.scope.get("haejwo_request_id") or request_id()
        key = request.headers.get("Idempotency-Key", "")
        binding_name = (
            "haejwo_test_oauth"
            if rt.config.app_env == "test"
            else "__Host-haejwo_oauth"
        )
        binding = request.cookies.get(binding_name, "")
        if op == "startGoogleLogin" and not re.fullmatch(
            r"[A-Za-z0-9_-]{32,128}", binding
        ):
            binding = secrets.token_urlsafe(32)
        try:
            if op == "completeGoogleLogin":
                return oauth.callback(
                    rt,
                    query,
                    cookie,
                    settings.initialize,
                    request.cookies.get(binding_name),
                )
            verified_backup = None
            verified_settings = None
            prepared_upload = None
            verified_review = None
            prepared_pc = None
            verified_document = None
            if op == "downloadFile":
                with rt.engine.begin() as conn:
                    u = UnitOfWork(conn)
                    owner = authenticate_request(u, cookie, expected_user)["id"]
                    snapshot = ref_snapshot(
                        u, file_access(u, owner, path["file_ref_id"])
                    )
                verified_document = fetch_refs(rt.storage, [snapshot])
            if (
                op
                in {
                    "importBackup",
                    "uploadContent",
                    "putAudioChunk",
                    "requestReview",
                    "approveReport",
                    "restoreDocument",
                    "submitPcResult",
                }
                or op in settings_flow.REMOTE_OPERATIONS
            ):
                # Authenticate before IO and reauthenticate before the commit.
                # Do not retain a business transaction during provider verification.
                with rt.engine.begin() as conn:
                    u = UnitOfWork(conn)
                    owner = authenticate_request(u, cookie, expected_user)["id"]
                    require(
                        request.headers.get("origin") == rt.config.origin
                        and hmac.compare_digest(
                            request.headers.get("X-CSRF-Token", ""),
                            csrf(rt.config.session_secret, cookie),
                        ),
                        "CSRF_INVALID",
                        403,
                    )
                    require(1 <= len(key) <= 128, "VALIDATION_ERROR", 422)
                    prior = u.one("command_keys", user_id=owner, scope=op, key=key)
                    if prior:
                        require(
                            prior["request_digest"]
                            == command_digest(body, path, query),
                            "IDEMPOTENCY_CONFLICT",
                        )
                    context = None
                    if not prior:
                        if op == "uploadContent":
                            validate_stage(u, owner, path["upload_id"], body)
                        elif op == "putAudioChunk":
                            _, old_chunk = transcription.chunk_context(
                                u, owner, body, path
                            )
                            context = old_chunk is None
                        elif op == "restoreDocument":
                            context = document.restore_context(u, owner, body, path)[-1]
                        elif op == "submitPcResult":
                            context = pc_flow.read_context(
                                u, owner, body, path, query, rt
                            )
                        elif op in {"requestReview", "approveReport"}:
                            context = review.file_verification_context(
                                u, owner, body, path, rt, op
                            )
                        else:
                            context = (
                                lifecycle.backup_uploads(u, owner, body)
                                if op == "importBackup"
                                else settings_flow.verification_context(
                                    u, op, owner, body
                                )
                            )
                if not prior:
                    if op == "importBackup":
                        verified_backup = lifecycle.verify_backup_uploads(
                            rt, owner, context
                        )
                    elif op == "uploadContent":
                        prepared_upload = prepare_object(rt.storage, body)
                    elif op == "putAudioChunk":
                        if context:
                            prepared_upload = prepare_object(rt.storage, body["file"])
                    elif op == "restoreDocument":
                        raw = read_snapshot(rt.storage, context)
                        verified_document = (
                            context,
                            raw,
                            prepare_object(rt.storage, raw),
                        )
                    elif op == "submitPcResult":
                        prepared_pc = pc_flow.perform_read(rt, context)
                    elif op in {"requestReview", "approveReport"}:
                        verified_review = fetch_refs(rt.storage, context)
                    else:
                        verified_settings = settings_flow.verify_remote(
                            rt, op, owner, body, context
                        )

            def commit_request(conn):
                if (
                    op in service_ops.AUDIT_ACTIONS
                    and conn.dialect.name == "postgresql"
                ):
                    conn.exec_driver_sql(
                        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"
                    )
                u = UnitOfWork(conn)
                actor = None
                if op not in PUBLIC:
                    user = authenticate_request(u, cookie, expected_user)
                    actor = user["id"]
                    request.scope["haejwo_actor_id"] = actor
                    if op == "getRequest":
                        # An authenticated detail retrieval is an opportunity,
                        # not a confirmation.
                        # Plain GET/prefetch cannot establish an opportunity.
                        query["_verified_view"] = hmac.compare_digest(
                            request.headers.get("X-CSRF-Token", ""),
                            csrf(rt.config.session_secret, cookie),
                        )
                    if is_mutation:
                        require(
                            request.headers.get("origin") == rt.config.origin
                            and hmac.compare_digest(
                                request.headers.get("X-CSRF-Token", ""),
                                csrf(rt.config.session_secret, cookie),
                            ),
                            "CSRF_INVALID",
                            403,
                        )
                        participants = None
                        if op in service_ops.MUTATIONS:
                            participants = auth.service_operator_mutation_users(
                                u, actor, op, body, path
                            )
                            query["_locked_user_ids"] = participants
                        elif op in review_flow.REVIEW_MUTATIONS:
                            participants = review_flow.mutation_users(
                                u, actor, op, body, path
                            )
                        if participants is not None:
                            u.lock_users(*participants)
                        u.get("users", actor, lock=True)
                        # 잠금을 기다리는 사이 세션이 만료되거나 회수될 수 있다.
                        u.timestamp = u.clock()
                        authenticate_request(u, cookie, expected_user)
                        if participants is not None:
                            current_participants = (
                                auth.service_operator_mutation_users(
                                    u, actor, op, body, path
                                )
                                if op in service_ops.MUTATIONS
                                else review_flow.mutation_users(
                                    u, actor, op, body, path
                                )
                            )
                            require(
                                set(current_participants) <= set(participants),
                                "INVALID_STATE",
                                409,
                                "변경 대상이 바뀌었습니다. 다시 시도하세요.",
                            )
                record = None
                request_digest = None
                if is_mutation and op not in NO_KEY:
                    require(
                        1 <= len(key) <= 128,
                        "VALIDATION_ERROR",
                        422,
                        "Idempotency-Key가 필요합니다.",
                    )
                    request_digest = command_digest(body, path, query)
                    record = u.one(
                        "command_keys", user_id=actor, scope=op, key=key, live=False
                    )
                    if record and record["expires_at"] <= u.timestamp:
                        remove_expired_command(u, actor, op, key)
                        record = None
                    if record:
                        require(
                            record["request_digest"] == request_digest,
                            "IDEMPOTENCY_CONFLICT",
                        )
                        # 응답 원문/비밀을 보관하지 않고 기존 결과를 재인가한다.
                        from app.core.command_replay import replay

                        value = replay(u, actor, op, record, body, path, query, rt)
                if not record:
                    token = COMMAND_KEY.set(key)
                    try:
                        if op == "logout":
                            revoke_session(u, cookie)
                            value = {}
                        elif op == "startGoogleLogin":
                            value = oauth.start(
                                u, actor, body, path, query, rt, browser_binding=binding
                            )
                        elif op == "importBackup":
                            value = lifecycle.import_backup(
                                u,
                                actor,
                                body,
                                path,
                                query,
                                rt,
                                verified=verified_backup,
                            )
                        elif op == "uploadContent":
                            require(prepared_upload is not None)
                            value = document.upload_content(
                                u,
                                actor,
                                body,
                                path,
                                query,
                                rt,
                                prepared=prepared_upload,
                            )
                        elif op == "putAudioChunk":
                            value = transcription.chunk(
                                u,
                                actor,
                                body,
                                path,
                                query,
                                rt,
                                prepared=prepared_upload,
                            )
                        elif op in {"restoreDocument", "downloadFile"}:
                            value = OPERATIONS[op](
                                u,
                                actor,
                                body,
                                path,
                                query,
                                rt,
                                verified=verified_document,
                            )
                        elif op == "submitPcResult":
                            value = pc_flow.result(
                                u, actor, body, path, query, rt, prepared=prepared_pc
                            )
                        elif op in {"requestReview", "approveReport"}:
                            require(verified_review is not None)
                            value = OPERATIONS[op](
                                u,
                                actor,
                                body,
                                path,
                                query,
                                rt,
                                verified=verified_review,
                            )
                        elif op in settings_flow.REMOTE_OPERATIONS:
                            value = OPERATIONS[op](
                                u,
                                actor,
                                body,
                                path,
                                query,
                                rt,
                                verified=verified_settings,
                            )
                        else:
                            value = OPERATIONS[op](u, actor, body, path, query, rt)
                    finally:
                        COMMAND_KEY.reset(token)
                    if is_mutation and actor:
                        if op not in {
                            "heartbeatDevice",
                            "heartbeatEdit",
                            "lookupOpsUser",
                        }:
                            u.bump(actor)
                        if counts_as_activity(u, op, body, path):
                            touch_session(u, cookie)
                        if op not in NO_KEY:
                            ref = (
                                (value.get("id") or value.get("job_id"))
                                if isinstance(value, dict)
                                else None
                            )
                            if op in {
                                "startChannelConnection",
                                "completeChannelConnection",
                            } and isinstance(value, dict):
                                ref = value.get("integration_id")
                            if op == "startWorkflow":
                                ref = value["workflow"]["id"]
                            # UUID result 참조만 저장한다.
                            try:
                                ref = str(UUID(ref)) if ref else None
                            except ValueError:
                                ref = None
                            context = None
                            if op == "importBackup":
                                # Only status and authorized resource IDs are
                                # returned, never uploaded bytes or body.
                                context = value
                                ref = value["revision_id"] or value["report_id"]
                            record_command(
                                u, actor, op, key, request_digest, ref, status, context
                            )
                if isinstance(value, Response):
                    return value
                payload = jsonable_encoder(
                    {
                        "data": value,
                        "request_id": req_id,
                        "server_time": u.timestamp,
                        **(
                            {"state_version": u.get("users", actor)["state_version"]}
                            if actor
                            else {}
                        ),
                    }
                )
                if success_schema:
                    try:
                        validate(success_schema, payload)
                    except AppError:
                        logging.getLogger("haejwo").error(
                            "response contract mismatch op=%s", op
                        )
                        raise AppError(
                            "INTERNAL_ERROR",
                            500,
                            "응답 계약 검증 실패",
                            owner="backend",
                        ) from None
                response = JSONResponse(
                    payload, status_code=status, headers={"Cache-Control": "no-store"}
                )
                if op == "startGoogleLogin":
                    response.set_cookie(
                        binding_name,
                        binding,
                        httponly=True,
                        secure=rt.config.cookie_secure,
                        samesite="lax",
                        path="/",
                        max_age=600,
                    )
                if op == "getMe":
                    response.headers["X-CSRF-Token"] = csrf(
                        rt.config.session_secret, cookie
                    )
                if op == "logout":
                    response.delete_cookie("haejwo_session", path="/")
                return response

            return run_db_transaction(rt.engine, commit_request, retry=op not in PUBLIC)
        except SQLAlchemyError as error:
            if op == "exportTeamBackup":
                raise AppError("INTERNAL_ERROR", 500, owner="backend") from None
            if op == "getHealth":
                raise AppError(
                    "SERVICE_UNAVAILABLE",
                    503,
                    "서비스 상태 확인 불가",
                    owner="operator",
                ) from None
            if isinstance(error, IntegrityError):
                raise AppError(
                    "INVALID_STATE", 409, "데이터 무결성 제약을 확인하세요."
                ) from None
            raise
        except Exception as error:
            if op == "exportTeamBackup" and not isinstance(error, AppError):
                raise AppError("INTERNAL_ERROR", 500, owner="backend") from None
            raise

    def route_factory(operation, status, success_schema):
        op = operation["operationId"]

        async def endpoint(request: Request):
            request.scope["haejwo_operation"] = op
            request.scope["haejwo_request_id"] = request_id()
            path = dict(request.path_params)
            query = dict(request.query_params)
            query["_request_id"] = request.scope["haejwo_request_id"]
            for key, value in path.items():
                if key.endswith("_id"):
                    try:
                        path[key] = str(UUID(value))
                    except ValueError:
                        raise AppError("VALIDATION_ERROR", 422) from None
            for param in operation.get("parameters", []):
                param = resolve(param)
                if param.get("in") == "query":
                    name = param["name"]
                    if param.get("required"):
                        require(name in query, "VALIDATION_ERROR", 422)
                    if name in query:
                        schema = param.get("schema", {})
                        value = query[name]
                        if schema.get("type") == "integer":
                            try:
                                value = int(value)
                            except ValueError:
                                raise AppError("VALIDATION_ERROR", 422) from None
                        validate(schema, value)
                        query[name] = value
            content = operation.get("requestBody", {}).get("content", {})
            body = {}
            if op not in PUBLIC and request.method not in {"GET", "HEAD"}:
                cookie = request.cookies.get("haejwo_session")
                require(bool(cookie), "AUTH_REQUIRED", 401, "로그인이 필요합니다.")
                rt = runtime()

                def preauthorize():
                    with rt.engine.begin() as conn:
                        user = authenticate_request(
                            UnitOfWork(conn),
                            cookie,
                            request.headers.get("X-Haejwo-User"),
                        )
                    request.scope["haejwo_actor_id"] = user["id"]
                    require(
                        request.headers.get("origin") == rt.config.origin
                        and hmac.compare_digest(
                            request.headers.get("X-CSRF-Token", ""),
                            csrf(rt.config.session_secret, cookie),
                        ),
                        "CSRF_INVALID",
                        403,
                    )

                await run_in_threadpool(preauthorize)
            if "application/json" in content:
                limit = min(
                    MAX_JSON_BYTES, operation.get("x-request-max-bytes", MAX_JSON_BYTES)
                )
                raw = b"".join(
                    [chunk async for chunk in bounded_stream(request, limit)]
                )
                if raw:
                    try:
                        body = json.loads(raw)
                    except ValueError:
                        raise AppError("VALIDATION_ERROR", 422) from None
                validate(content["application/json"]["schema"], body)
            elif "application/octet-stream" in content:
                buf = bytearray()
                async for chunk in request.stream():
                    buf.extend(chunk)
                    require(len(buf) <= 50_000_000, "FILE_SIZE_LIMIT", 413)
                body = bytes(buf)
            elif "multipart/form-data" in content:
                try:
                    form = await MultiPartParser(
                        request.headers,
                        bounded_stream(request, MAX_MULTIPART_BYTES, multipart=True),
                        max_files=1,
                        max_fields=20,
                    ).parse()
                except MultipartLimit:
                    raise AppError("FILE_SIZE_LIMIT", 413) from None
                except MultiPartException:
                    raise AppError("VALIDATION_ERROR", 400) from None
                async with form:
                    body = dict(form)
                    for k in ("seq", "offset_ms", "duration_ms"):
                        try:
                            body[k] = int(body[k])
                        except ValueError, TypeError, KeyError:
                            raise AppError("VALIDATION_ERROR", 422) from None
                    require(hasattr(body.get("file"), "read"), "VALIDATION_ERROR", 422)
                    validate(
                        content["multipart/form-data"]["schema"],
                        {**body, "file": "binary"},
                    )
                    body["file"] = await body["file"].read(50_000_001)
                    require(len(body["file"]) <= 50_000_000, "FILE_SIZE_LIMIT", 413)
            return await run_in_threadpool(
                dispatch, request, op, body, path, query, status, success_schema
            )

        endpoint.__name__ = op
        return endpoint

    # 구현된 경로만 공개한다. 미구현 경로는 계약 원본에 남겨 추적한다.
    active = {}
    for path, methods in CONTRACT["paths"].items():
        for method, op in methods.items():
            if not isinstance(op, dict) or op.get("operationId") not in (
                OPERATIONS.keys() | {"logout"}
            ):
                continue
            status = int(
                next(k for k in op["responses"] if k.startswith("2") or k == "303")
            )
            schema = (
                resolve(op["responses"][str(status)])
                .get("content", {})
                .get("application/json", {})
                .get("schema")
            )
            app.add_api_route(
                "/api/v1" + path,
                route_factory(op, status, schema),
                methods=[method.upper()],
                operation_id=op["operationId"],
                status_code=status,
            )
            active.setdefault("/api/v1" + path, {})[method] = op

    @app.get("/api/v1/events", operation_id="streamEvents")
    async def events(request: Request):
        request.scope["haejwo_operation"] = "streamEvents"
        cookie = request.cookies.get("haejwo_session")

        def read_state():
            with runtime().engine.begin() as conn:
                return authenticate_request(
                    UnitOfWork(conn), cookie, request.headers.get("X-Haejwo-User")
                )["state_version"]

        await run_in_threadpool(read_state)

        async def stream():
            prior = -1
            tick = 0
            while not await request.is_disconnected():
                try:
                    value = await run_in_threadpool(read_state)
                except AppError:
                    return
                if value != prior:
                    event = {
                        "state_version": value,
                        "areas": ["all"],
                        "server_time": now().isoformat(),
                    }
                    yield (
                        f"id: {value}\n"
                        "event: state_changed\n"
                        f"data: {json.dumps(event)}\n\n"
                    )
                    prior = value
                if tick % 8 == 0:
                    yield ": heartbeat\n\n"
                tick += 1
                await asyncio.sleep(2)

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    active["/api/v1/events"] = CONTRACT["paths"]["/events"]
    if config.app_env == "test" and config.use_test_adapters:

        @app.get("/test/isolation", include_in_schema=False)
        def test_isolation(request: Request):
            # Only a fresh run named by the isolated runner may prepare fixtures.
            require(
                bool(config.test_login_key)
                and hmac.compare_digest(
                    request.headers.get("X-Test-Key", ""), config.test_login_key
                ),
                "ACCESS_DENIED",
                403,
            )
            import re

            require(
                bool(re.fullmatch(r"haejwo-e2e-[a-z0-9]{12,32}", config.test_run_id)),
                "RESOURCE_NOT_FOUND",
                404,
            )
            return JSONResponse(
                {"run_id": config.test_run_id}, headers={"Cache-Control": "no-store"}
            )

        @app.post("/test/session", include_in_schema=False)
        def test_login(request: Request, email: str):
            request.scope["haejwo_operation"] = "testSession"
            require(
                bool(config.test_login_key)
                and hmac.compare_digest(
                    request.headers.get("X-Test-Key", ""), config.test_login_key
                ),
                "ACCESS_DENIED",
                403,
            )
            with runtime().engine.begin() as conn:
                u = UnitOfWork(conn)
                user = u.one("users", email=email, status="active")
                require(
                    user and email.endswith("@example.test"), "RESOURCE_NOT_FOUND", 404
                )
                previous = request.cookies.get("haejwo_session")
                revoke_session(u, previous)
                token = issue_session(u, user["id"])
            resp = JSONResponse({"user_id": user["id"]})
            resp.set_cookie(
                "haejwo_session",
                token,
                httponly=True,
                secure=config.cookie_secure,
                samesite="lax",
            )
            return resp

    # 실제 노출한 계약만 Swagger에 표시한다. 원본 전체 YAML은 별도 보존.
    app.openapi = lambda: {**CONTRACT, "servers": [{"url": "/"}], "paths": active}
    return app


app = create_app()
