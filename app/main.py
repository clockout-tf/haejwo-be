import hmac
import logging
import re
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import JSONResponse, RedirectResponse, Response
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.routing import Match

from app.api import dashboard as dashboard_api
from app.api.authentication import (
    authenticate_request,
    counts_as_activity,
    require_mutation_csrf,
)
from app.api.events import stream_events
from app.api.operations_audit import audit_backup_failure, audit_ops_failure
from app.api.request_body import read_request_body
from app.api.testing import create_test_router
from app.bootstrap import COMMAND_KEY, ApiRuntime, Runtime
from app.core.config import Config
from app.core.contracts import CONTRACT, digest, resolve, validate
from app.core.exceptions import AppError, require
from app.core.surface import ApiSurface
from app.modules import (
    auth,
    delivery,
    document,
    evidence,
    lifecycle,
    reminder,
    report,
    review,
    service_ops,
    settings,
    support,
    transcription,
    workflow,
)
from app.modules.auth import (
    csrf,
    oauth,
    revoke_session,
    touch_session,
)
from app.modules.document import company_documents
from app.modules.lifecycle import deletion
from app.modules.workflow import pc
from app.platform.database.commands import (
    find_command,
    record_command,
    remove_expired_command,
)
from app.platform.database.store import UnitOfWork, run_uow_transaction
from app.platform.database.store import uid as uid
from app.platform.lookup_admission import LookupAdmission
from app.platform.observability import AccessTelemetry, request_id
from app.platform.storage.files import (
    fetch_refs,
    file_access,
    ref_snapshot,
    sha,
)
from app.use_cases import (
    auth_flow,
    classification_flow,
    company_flow,
    delivery_flow,
    document_flow,
    input_flow,
    owner_backups,
    pc_flow,
    reminder_flow,
    report_flow,
    request_flow,
    review_flow,
    service_ops_flow,
    settings_flow,
    support_flow,
    template_registration_flow,
    transcription_flow,
    workflow_flow,
)

MODULES = [
    dashboard_api,
    classification_flow,
    auth_flow,
    company_flow,
    pc_flow,
    document_flow,
    input_flow,
    owner_backups,
    workflow_flow,
    report_flow,
    reminder_flow,
    delivery_flow,
    settings_flow,
    template_registration_flow,
    review_flow,
    support_flow,
    service_ops_flow,
    transcription_flow,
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
    support,
    service_ops,
]
OPERATIONS = {
    key: value for module in MODULES for key, value in module.OPERATIONS.items()
}
PUBLIC = {
    "startGoogleLogin",
    "completeGoogleLogin",
    "startOpsGoogleLogin",
    "completeOpsGoogleLogin",
    "getHealth",
}
NO_KEY = PUBLIC | {
    *classification_flow.PREVIEWS,
    "logout",
    "logoutOps",
    "heartbeatDevice",
    "heartbeatEdit",
    "exportTeamBackup",
    "lookupOpsUser",
    "adminLookupMember",
}
LOOKUP_OPERATIONS = {
    "adminLookupMember",
    "lookupReviewer",
    "searchReviewers",
    "lookupCompanyMember",
}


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


OPERATIONS.update({"getHealth": health})


def create_app(config: Config | None = None) -> FastAPI:
    config = config or Config()

    @asynccontextmanager
    async def lifespan(app):
        try:
            if not hasattr(app.state, "runtime"):
                app.state.runtime = (
                    ApiRuntime(config)
                    if config.api_surface is ApiSurface.OPERATOR
                    else Runtime(config)
                )
            if config.api_surface is ApiSurface.MEMBER:
                app.state.runtime.telemetry.observe_backlog(app.state.runtime.engine)
            if config.api_surface is ApiSurface.MEMBER and (
                config.app_env != "test" or config.install_default_catalog_in_test
            ):
                from app.use_cases.default_catalog import (
                    ensure_default_catalog,
                    prepare_dashboard_templates,
                )

                await run_in_threadpool(ensure_default_catalog, app.state.runtime)
                await run_in_threadpool(prepare_dashboard_templates, app.state.runtime)
            yield
        finally:
            runtime = getattr(app.state, "runtime", None)
            if runtime is not None:
                try:
                    runtime.telemetry.shutdown()
                finally:
                    runtime.engine.dispose()

    local_docs = config.app_env == "test" and config.use_test_adapters
    app = FastAPI(
        title="해줘 backend",
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/docs" if local_docs else None,
        swagger_ui_oauth2_redirect_url=None,
        redoc_url=None,
        openapi_url="/openapi.json" if local_docs else None,
    )

    def runtime():
        return app.state.runtime

    def audit_engine():
        return runtime().engine

    app.add_middleware(AccessTelemetry, runtime=runtime)

    @app.exception_handler(AppError)
    async def app_error(request, exc):
        try:
            await run_in_threadpool(
                audit_backup_failure, audit_engine, request, exc.status
            )
            await run_in_threadpool(
                audit_ops_failure, audit_engine, request, exc.status
            )
        except Exception:
            exc = AppError("INTERNAL_ERROR", 500, owner="backend")
        request.scope["haejwo_error_code"] = exc.info["code"]
        headers = {"Cache-Control": "no-store"}
        if config.api_surface is ApiSurface.OPERATOR and request.scope.get(
            "haejwo_operation"
        ) in {"completeGoogleLogin", "completeOpsGoogleLogin"}:
            reason = {"ACCESS_DENIED": "denied", "OAUTH_STATE_INVALID": "expired"}.get(
                exc.info["code"], "unavailable"
            )
            return RedirectResponse(f"/?login={reason}", 303, headers=headers)
        if (
            config.api_surface is ApiSurface.OPERATOR
            and request.scope.get("haejwo_operation") == "completeGoogleLogin"
        ):
            reason = {"ACCESS_DENIED": "denied", "OAUTH_STATE_INVALID": "expired"}.get(
                exc.info["code"], "unavailable"
            )
            return RedirectResponse(f"/?login={reason}", 303, headers=headers)
        if (
            exc.status == 429
            and exc.info["code"] in {"REQUEST_RATE_LIMIT", "SSE_CONNECTION_LIMIT"}
            and isinstance(exc.retry_after_seconds, int)
            and not isinstance(exc.retry_after_seconds, bool)
        ):
            headers["Retry-After"] = str(exc.retry_after_seconds)
        return JSONResponse(
            {"error": exc.info},
            status_code=exc.status,
            headers=headers,
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request, exc):
        if exc.status_code == 404 and request.url.path.startswith("/api/v1/"):
            return await app_error(
                request, AppError("RESOURCE_NOT_FOUND", 404, "대상을 찾을 수 없습니다.")
            )
        if exc.status_code == 405 and request.url.path.startswith("/api/v1/"):
            allowed = set()
            for route in app.routes:
                match, _ = route.matches(request.scope)
                if match is Match.PARTIAL:
                    allowed.update(getattr(route, "methods", None) or ())
            response = await app_error(
                request,
                AppError(
                    "METHOD_NOT_ALLOWED",
                    405,
                    "허용된 HTTP 메서드를 확인하세요.",
                    owner="undetermined",
                ),
            )
            if response.status_code == 405:
                response.headers["Allow"] = ", ".join(sorted(allowed)) or (
                    exc.headers or {}
                ).get("Allow", "")
            return response
        return await http_exception_handler(request, exc)

    @app.exception_handler(Exception)
    async def generic_error(request, exc):
        logging.getLogger("haejwo").error(
            "request failed exception=%s", type(exc).__name__
        )
        e = AppError("INTERNAL_ERROR", 500, owner="backend")
        request.scope["haejwo_error_code"] = e.info["code"]
        try:
            await run_in_threadpool(audit_backup_failure, audit_engine, request, 500)
            await run_in_threadpool(audit_ops_failure, audit_engine, request, 500)
        except Exception:
            logging.getLogger("haejwo").error("team backup audit failed")
        return JSONResponse(
            {"error": e.info}, status_code=500, headers={"Cache-Control": "no-store"}
        )

    def dispatch(request, op, body, path, query, status, success_schema):
        rt = runtime()
        cookie = config.api_surface.session_token(
            request.cookies,
            test_mode=config.app_env == "test",
            secure=config.cookie_secure,
        )
        expected_user = request.headers.get("X-Haejwo-User")
        method = request.method
        is_mutation = method not in {"GET", "HEAD"}
        _actor = None
        req_id = request.scope.get("haejwo_request_id") or request_id()
        key = request.headers.get("Idempotency-Key", "")
        binding_name = (
            "haejwo_test_oauth"
            if rt.config.app_env == "test"
            else ("__Host-haejwo_oauth" if rt.config.cookie_secure else "haejwo_oauth")
        )
        if config.api_surface is ApiSurface.OPERATOR:
            binding_name += "_operator"
        binding = request.cookies.get(binding_name, "")
        if op in {"startGoogleLogin", "startOpsGoogleLogin"} and not re.fullmatch(
            r"[A-Za-z0-9_-]{32,128}", binding
        ):
            binding = secrets.token_urlsafe(32)
        try:
            if op in {"completeGoogleLogin", "completeOpsGoogleLogin"}:
                return auth_flow.complete_google_login(
                    rt,
                    query,
                    cookie,
                    request.cookies.get(binding_name),
                )
            prepared_request = request_flow.RequestPreparation()
            physical_usage = None
            if (
                op == "getOpsUsage"
                and query.get("scope") == "service"
                and not query.get("user_id")
                and not query.get("org_id")
                and rt.physical_storage
            ):
                with rt.engine.begin() as conn:
                    u = UnitOfWork(conn)
                    owner = authenticate_request(u, cookie, expected_user)["id"]
                    request.scope["haejwo_actor_id"] = owner
                    auth.require_service_admin(u, owner, lock=False)
                physical_bytes = rt.physical_storage.physical_usage()
                if physical_bytes is not None:
                    physical_usage = (physical_bytes, datetime.now(timezone.utc))
            if op == "downloadFile":
                from app.modules.classification import authorize_file_export

                pc_claim = request.headers.get("X-Haejwo-PC-Claim")
                with rt.engine.begin() as conn:
                    u = UnitOfWork(conn)
                    owner = authenticate_request(u, cookie, expected_user)["id"]
                    snapshot = ref_snapshot(
                        u,
                        file_access(
                            u,
                            owner,
                            path["file_ref_id"],
                            allow_pc_output=bool(pc_claim),
                        ),
                    )
                    authorize_file_export(u, owner, path["file_ref_id"])
                prepared_request = request_flow.RequestPreparation(
                    document=fetch_refs(rt.storage, [snapshot]), pc_write=bool(pc_claim)
                )
            if request_flow.needs_verification(op):
                # Authenticate before IO and reauthenticate before the commit.
                # Do not retain a business transaction during provider verification.
                with rt.engine.begin() as conn:
                    u = UnitOfWork(conn)
                    owner = authenticate_request(u, cookie, expected_user)["id"]
                    require_mutation_csrf(
                        request,
                        cookie,
                        expected_origin=rt.config.origin,
                        session_secret=rt.config.session_secret,
                    )
                    require(1 <= len(key) <= 128, "VALIDATION_ERROR", 422)
                    prior = find_command(u, owner, op, key)
                    if prior:
                        require(
                            prior["request_digest"]
                            == command_digest(body, path, query),
                            "IDEMPOTENCY_CONFLICT",
                        )
                    if not prior:
                        context = request_flow.verification_context(
                            u, op, owner, body, path, query, rt
                        )
                if not prior:
                    prepared_request = request_flow.verify_request(
                        rt, op, owner, body, context
                    )

            def commit_request(u: UnitOfWork):
                actor = None
                if op not in PUBLIC:
                    user = authenticate_request(u, cookie, expected_user)
                    actor = user["id"]
                    if op == "downloadFile":
                        authorize_file_export(u, actor, path["file_ref_id"])
                        if pc_claim:
                            require(
                                pc.claimed_storage_file(
                                    u,
                                    actor,
                                    u.get("file_refs", path["file_ref_id"]),
                                    claim_token=pc_claim,
                                ),
                                "PC_COMMAND_CONFLICT",
                            )
                    if config.api_surface is ApiSurface.OPERATOR and op == "getMe":
                        auth.require_service_admin(u, actor)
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
                        require_mutation_csrf(
                            request,
                            cookie,
                            expected_origin=rt.config.origin,
                            session_secret=rt.config.session_secret,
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
                        elif op == "createOpsSupportReply":
                            participants = support_flow.reply_participants(
                                u, actor, path
                            )
                        elif op in company_flow.OPERATIONS:
                            participants = company_flow.lock_participants(
                                u, op, actor, body, path
                            )
                            query["_locked_user_ids"] = participants
                        elif op == "adminAddTeamMember":
                            auth.admin(u, actor, path["org_id"])
                            participants = [actor, path["user_id"]]
                        if participants is not None:
                            u.lock_users(*participants)
                        auth.user_by_id(u, actor, lock=True)
                        # 잠금을 기다리는 사이 세션이 만료되거나 회수될 수 있다.
                        u.timestamp = u.clock()
                        authenticate_request(u, cookie, expected_user)
                        if participants is not None:
                            if op in service_ops.MUTATIONS:
                                current_participants = (
                                    auth.service_operator_mutation_users(
                                        u, actor, op, body, path
                                    )
                                )
                            elif op == "createOpsSupportReply":
                                current_participants = support_flow.reply_participants(
                                    u, actor, path
                                )
                            elif op in company_flow.OPERATIONS:
                                current_participants = company_flow.lock_participants(
                                    u, op, actor, body, path
                                )
                            elif op == "adminAddTeamMember":
                                current_participants = participants
                            else:
                                current_participants = review_flow.mutation_users(
                                    u, actor, op, body, path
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
                    record = find_command(u, actor, op, key, live=False)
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

                        if op in classification_flow.OPERATIONS:
                            value = classification_flow.replay(
                                u, actor, op, record["result_ref"], path
                            )
                        else:
                            value = replay(u, actor, op, record, body, path, query, rt)
                if not record:
                    token = COMMAND_KEY.set(key)
                    try:
                        if op in {"logout", "logoutOps"}:
                            revoke_session(u, cookie)
                            value = {}
                        elif op in {"startGoogleLogin", "startOpsGoogleLogin"}:
                            login_body = (
                                {"requested_scopes": ["identity"], "return_to": "/"}
                                if op == "startOpsGoogleLogin"
                                else body
                            )
                            value = oauth.start(
                                u,
                                actor,
                                login_body,
                                path,
                                query,
                                rt,
                                browser_binding=binding,
                            )
                        elif op == "getOpsUsage":
                            value = service_ops_flow.get_storage_usage(
                                u,
                                actor,
                                body,
                                path,
                                query,
                                rt,
                                physical_usage=physical_usage,
                            )
                        else:
                            handled, value = request_flow.execute_prepared(
                                u,
                                rt,
                                op,
                                actor,
                                body,
                                path,
                                query,
                                OPERATIONS[op],
                                prepared_request,
                            )
                            if not handled:
                                value = OPERATIONS[op](u, actor, body, path, query, rt)
                    finally:
                        COMMAND_KEY.reset(token)
                    if is_mutation and actor:
                        if op not in {
                            "heartbeatDevice",
                            "heartbeatEdit",
                            "lookupOpsUser",
                            "adminLookupMember",
                        }:
                            u.bump(actor)
                        if counts_as_activity(u, actor, op, body, path):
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
                            if op in {
                                "designateCompanyPcInputSource",
                                "revokeCompanyPcInputSource",
                            } and isinstance(value, dict):
                                ref = value.get("designation_id")
                            if op == "startWorkflow":
                                ref = value["workflow"]["id"]
                            if op == "replaceInputRoleSelection":
                                ref = path["run_id"]
                            if op in company_documents.COMMANDS:
                                ref = value["version_id"]
                            # UUID result 참조만 저장한다.
                            try:
                                ref = str(UUID(ref)) if ref else None
                            except ValueError:
                                ref = None
                            context = None
                            if op == "previewOpsCompanyRetirement":
                                ref = value["company_id"]
                                context = jsonable_encoder(value)
                            if op == "previewCompanyAssetDelete":
                                ref = value["resource"]["id"]
                                context = jsonable_encoder(
                                    {**value, "company_id": path["company_id"]}
                                )
                            if op == "deleteCompanyAsset":
                                ref = value["deletion_id"]
                            if op == "importBackup":
                                # Only status and authorized resource IDs are
                                # returned, never uploaded bytes or body.
                                context = value
                                ref = value["revision_id"] or value["report_id"]
                            if op == "importOwnerBackup":
                                context = value
                                ref = value["revision_id"]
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
                            {
                                "state_version": auth.user_by_id(u, actor)[
                                    "state_version"
                                ]
                            }
                            if actor
                            and success_schema
                            and "state_version"
                            in resolve(success_schema).get("properties", {})
                            else {}
                        ),
                    }
                )
                if success_schema:
                    try:
                        validate(
                            success_schema,
                            payload,
                            dashboard=op == "getDashboard",
                            revision_page=op == "listReportRevisions",
                        )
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
                if op in {"startGoogleLogin", "startOpsGoogleLogin"}:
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
                if op in {"logout", "logoutOps"}:
                    response.delete_cookie(
                        config.session_cookie_name,
                        path="/",
                        secure=config.cookie_secure,
                        httponly=True,
                        samesite="lax",
                    )
                return response

            return run_uow_transaction(
                rt.engine,
                commit_request,
                retry=op not in PUBLIC,
                repeatable_read=op in service_ops.AUDIT_ACTIONS,
            )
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

        async def admit_lookup_request(
            request: Request,
            rt: Runtime,
            path: dict[str, Any],
            query: dict[str, Any],
        ) -> None:
            cookie = config.api_surface.session_token(
                request.cookies,
                test_mode=config.app_env == "test",
                secure=config.cookie_secure,
            )

            def authorize_lookup() -> str:
                with rt.engine.begin() as conn:
                    u = UnitOfWork(conn)
                    actor = authenticate_request(
                        u, cookie, request.headers.get("X-Haejwo-User")
                    )["id"]
                    if op in {"adminLookupMember", "lookupCompanyMember"}:
                        require_mutation_csrf(
                            request,
                            cookie,
                            expected_origin=rt.config.origin,
                            session_secret=rt.config.session_secret,
                        )
                        if op == "lookupCompanyMember":
                            from app.modules.auth import companies

                            companies.authorize(
                                u, path["company_id"], actor, admin=True
                            )
                        else:
                            auth.authorize_admin_member_lookup(u, actor, path["org_id"])
                    else:
                        auth.authorize_reviewer_lookup(u, actor, query["nickname"])
                return actor

            actor = await run_in_threadpool(authorize_lookup)
            admission = LookupAdmission.from_url(
                rt.config.redis_url,
                rt.telemetry,
                rt.config.member_lookup_per_minute_limit,
                rt.config.member_lookup_per_day_limit,
            )
            try:
                decision = await admission.admit(actor, op)
            except RedisError:
                raise AppError(
                    "LOOKUP_ADMISSION_UNAVAILABLE",
                    503,
                    retryable=True,
                    owner="operator",
                ) from None
            finally:
                await admission.close()
            if not decision.allowed:
                raise AppError(
                    "REQUEST_RATE_LIMIT",
                    429,
                    retryable=True,
                    retry_after_seconds=decision.retry_after_seconds,
                    owner="frontend",
                )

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
            if op not in PUBLIC and request.method not in {"GET", "HEAD"}:
                cookie = config.api_surface.session_token(
                    request.cookies,
                    test_mode=config.app_env == "test",
                    secure=config.cookie_secure,
                )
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
                    require_mutation_csrf(
                        request,
                        cookie,
                        expected_origin=rt.config.origin,
                        session_secret=rt.config.session_secret,
                    )

                await run_in_threadpool(preauthorize)
            body = await read_request_body(request, operation)
            if op in LOOKUP_OPERATIONS:
                await admit_lookup_request(request, runtime(), path, query)
            return await run_in_threadpool(
                dispatch, request, op, body, path, query, status, success_schema
            )

        endpoint.__name__ = op
        return endpoint

    # 구현된 경로만 공개한다. 미구현 경로는 계약 원본에 남겨 추적한다.
    active = {}
    for path, methods in CONTRACT["paths"].items():
        if not config.api_surface.allows(path):
            continue
        for method, op in methods.items():
            if not isinstance(op, dict) or op.get("operationId") not in (
                OPERATIONS.keys() | {"logout", "logoutOps"}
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

    if config.api_surface is ApiSurface.MEMBER:
        app.add_api_route(
            "/api/v1/events",
            stream_events,
            methods=["GET"],
            operation_id="streamEvents",
        )

        active["/api/v1/events"] = CONTRACT["paths"]["/events"]
    if config.app_env == "test" and config.use_test_adapters:
        app.include_router(create_test_router(config))

    # 실제 노출한 계약만 Swagger에 표시한다. 원본 전체 YAML은 별도 보존.
    app.openapi = lambda: {**CONTRACT, "servers": [{"url": "/"}], "paths": active}
    return app


app = create_app()
