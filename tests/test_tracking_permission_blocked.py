"""PostgreSQL coverage for retrying document tracking after Drive permission repair."""

import json
from datetime import timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from app.core.config import Config
from app.core.exceptions import AppError
from app.modules.auth import credentials, oauth
from app.modules.auth.service import SCOPES
from app.modules.document import service as document
from app.modules.document import tracking
from app.modules.document.extraction import txt_extract
from app.modules.workflow import service as workflow
from app.modules.workflow.service import register_job
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork, create_engine
from app.platform.observability import Telemetry
from app.platform.storage.files import LocalStorage
from app.use_cases.auth_flow import complete_google_login
from app.workers.engine import due, execute, recover, reserve_dispatch
from scripts.seed import seed
from tests.fixtures.adapters import TestDocumentIndex as MemoryDocumentIndex


def test_권한재승인후_추적_스케줄러가_차단된_작업을_재개한다(
    postgres_database_url, tmp_path, monkeypatch
):
    engine = create_engine(postgres_database_url)
    metadata.create_all(engine)
    ids = seed(engine)
    storage = LocalStorage(tmp_path / "objects")
    config = Config(
        app_env="test",
        database_url=postgres_database_url,
        storage_dir=tmp_path / "objects",
        use_test_adapters=True,
        document_index_backend="memory",
        _env_file=None,
    )
    provider_permission_restored = False

    def collect(_integration, *_args):
        if not provider_permission_restored:
            raise AppError("OAUTH_SCOPE_REQUIRED", 403, "원본 권한을 다시 승인하세요.")
        return b"permission repaired content", "tracked.txt", "text/plain", None

    runtime = SimpleNamespace(
        engine=engine,
        config=config,
        telemetry=Telemetry(config),
        storage=storage,
        search=MemoryDocumentIndex(),
        adapters=SimpleNamespace(
            collect=collect,
            extract=lambda data, *_args: txt_extract(data),
            google=SimpleNamespace(
                protect_credentials=lambda values: {"synthetic": values}
            ),
        ),
    )
    try:
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            integration = u.one(
                "integrations", user_id=ids["author"], provider="google"
            )
            assert "drive_read" in integration["granted_scopes"]
            prior_success = u.timestamp - timedelta(days=1)
            source = u.add(
                "sources",
                user_id=ids["author"],
                kind="drive",
                purpose="input",
                integration_id=integration["id"],
                device_id=None,
                locator="tracking-permission-folder",
                status="active",
            )
            doc = u.add(
                "documents",
                owner_id=ids["author"],
                source_id=source["id"],
                external_id="tracking-permission-file",
                title="권한 복구 추적 문서",
                latest_version_id=None,
                tracked=True,
                last_successful_check_at=prior_success,
            )
            job = register_job(
                u,
                "track_document",
                doc["id"],
                ids["author"],
                effect_key=f"permission-repair:{uuid4()}",
            )

        assert execute(runtime, job["id"], worker="tracking-permission") is False

        with engine.begin() as connection:
            u = UnitOfWork(connection)
            failed_job = u.get("jobs", job["id"])
            assert failed_job["status"] == "blocked"
            assert failed_job["error_code"] == "OAUTH_SCOPE_REQUIRED"
            assert failed_job["attempt_count"] == 1
            assert (
                u.get("documents", doc["id"])["last_successful_check_at"]
                == prior_success
            )
            assert job["id"] not in due(runtime)
            assert job["id"] not in reserve_dispatch(runtime)
            job_count = len(u.rows("jobs", target_id=doc["id"], kind="track_document"))
            tracking.tick(u)
            assert (
                len(u.rows("jobs", target_id=doc["id"], kind="track_document"))
                == job_count
            )
            blocked = document.list_documents(
                u, ids["author"], {}, {}, {}, SimpleNamespace()
            )["items"][0]
            assert blocked["tracking_reason"] == "permission_required"
            assert blocked["last_successful_check_at"] == prior_success.isoformat()

        # The same explicit retry is rejected until a fresh OAuth completion
        # records a newer integration.updated_at than the failed attempt.
        with engine.begin() as connection:
            failed_at = UnitOfWork(connection).one(
                "job_attempts", job_id=job["id"], lease_epoch=1
            )["finished_at"]
        try:
            with engine.begin() as connection:
                workflow.retry_job(
                    UnitOfWork(connection),
                    ids["author"],
                    {},
                    {"job_id": job["id"]},
                    {},
                    runtime,
                )
        except AppError as error:
            assert error.info["code"] == "JOB_NOT_RETRYABLE"
        else:
            raise AssertionError("재승인 전 권한 오류 Job 재시도가 허용되었습니다.")

        # A routine refresh is not an authorization and must not restart tracking.
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            snapshot = u.get("integrations", integration["id"])
            assert credentials.finish_refresh(
                u,
                snapshot,
                snapshot,
                protected={"synthetic": {"access_token": "refreshed"}},
                expires_at=None,
                scopes=snapshot["granted_scopes"],
                reauth=False,
            )
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            tracking.tick(u)
            assert u.get("jobs", job["id"])["status"] == "blocked"
        try:
            with engine.begin() as connection:
                workflow.retry_job(
                    UnitOfWork(connection),
                    ids["author"],
                    {},
                    {"job_id": job["id"]},
                    {},
                    runtime,
                )
        except AppError as error:
            assert error.info["code"] == "JOB_NOT_RETRYABLE"
        else:
            raise AssertionError("일반 토큰 갱신으로 권한 오류 작업이 재개되었습니다.")

        class OAuthStateStore:
            def __init__(self):
                self.values = {}

            def set(self, key, value, **_kwargs):
                self.values[key] = value
                return True

            def get(self, key):
                return self.values.get(key)

            def getdel(self, key):
                return self.values.pop(key, None)

        redis = OAuthStateStore()
        monkeypatch.setattr(oauth, "redis_client", lambda _runtime: redis)
        config.google_client_id = "fixture-oauth-client"
        granted_scopes = "openid email profile"

        def exchange(_runtime, query, _binding):
            state_data = json.loads(redis.getdel("oauth:" + query["state"]))
            return (
                state_data,
                {
                    "sub": integration["account_ref"],
                    "email": "author@example.test",
                    "name": "작성자",
                },
                {
                    "access_token": "synthetic-access-after-reauth",
                    "refresh_token": "synthetic-refresh-after-reauth",
                    "scope": granted_scopes,
                },
            )

        monkeypatch.setattr(oauth, "exchange_callback", exchange)

        def authorize():
            with engine.begin() as connection:
                authorization = oauth.start(
                    UnitOfWork(connection),
                    ids["author"],
                    {"requested_scopes": ["drive_read"]},
                    {},
                    {},
                    runtime,
                    browser_binding="synthetic-browser",
                )
            state = parse_qs(urlsplit(authorization["authorization_url"]).query)[
                "state"
            ][0]
            response = complete_google_login(
                runtime,
                {"state": state, "code": "synthetic-authorization-code"},
                None,
                "synthetic-browser",
            )
            assert response.status_code == 303

        # An OAuth completion without Drive access is not enough to resume.
        authorize()
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            tracking.tick(u)
            assert u.get("jobs", job["id"])["status"] == "blocked"

        granted_scopes += " " + SCOPES["drive_read"]
        authorize()

        with engine.begin() as connection:
            u = UnitOfWork(connection)
            current_integration = u.get("integrations", integration["id"])
            assert current_integration["updated_at"] > failed_at

        # The normal maintenance worker invokes the tracking scheduler.
        recover(runtime)
        recover(runtime)
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            assert u.get("jobs", job["id"])["status"] == "pending"
            assert len(u.rows("jobs", target_id=doc["id"], kind="track_document")) == 1

        assert job["id"] in reserve_dispatch(runtime)
        # If the provider still denies access, do not loop without new consent.
        assert execute(runtime, job["id"], worker="tracking-permission-retry") is False
        recover(runtime)
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            assert u.get("jobs", job["id"])["status"] == "blocked"
            assert job["id"] not in reserve_dispatch(runtime)

        authorize()
        provider_permission_restored = True
        recover(runtime)
        assert job["id"] in reserve_dispatch(runtime)
        assert execute(runtime, job["id"], worker="tracking-permission-retry") is True

        with engine.begin() as connection:
            u = UnitOfWork(connection)
            completed = u.get("jobs", job["id"])
            current_doc = u.get("documents", doc["id"])
            assert completed["status"] == "succeeded"
            assert completed["recovery_round"] == 2
            assert completed["lease_epoch"] == 3
            assert current_doc["last_successful_check_at"] > prior_success
            assert len(u.rows("document_versions", document_id=doc["id"])) == 1
            visible = document.list_documents(
                u, ids["author"], {}, {}, {}, SimpleNamespace()
            )["items"][0]
            assert visible["tracking_reason"] is None
            assert visible["last_successful_check_at"] == (
                current_doc["last_successful_check_at"].isoformat()
            )
    finally:
        engine.dispose()
