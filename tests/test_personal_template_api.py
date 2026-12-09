"""공식 multipart 계약으로 개인 양식을 등록하고 관리한다."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from time import monotonic
from uuid import uuid4

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from app import main as app_main
from app.bootstrap import Runtime
from app.core.config import Config
from app.core.exceptions import AppError
from app.main import create_app
from app.modules.auth.service import csrf, issue_session
from app.modules.lifecycle import deletion
from app.modules.lifecycle.purge import expire_due
from app.modules.settings.personal_templates import set_personal_template_enabled
from app.modules.settings.service import enabled_templates, template_if_enabled
from app.modules.workflow import service as workflow
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import (
    MAX_QUOTA,
    create_ref,
    grant,
    revoke_review_grants,
)
from scripts.seed import seed
from tests.api_contract_checks import assert_error
from tests.fixtures.template_assets import mapped_schema, template_docx


@pytest.fixture
def personal_template_case(postgres_database_url, tmp_path, validate_pdf_test_fonts):
    regular, bold = validate_pdf_test_fonts
    config = Config(
        _env_file=None,
        app_env="test",
        use_test_adapters=True,
        cookie_secure=False,
        database_url=postgres_database_url,
        document_index_backend="memory",
        storage_dir=tmp_path,
        session_secret="personal-template-test-secret",
        origin="http://testserver",
        pdf_font_regular=regular,
        pdf_font_bold=bold,
    )
    runtime = Runtime(config)
    metadata.create_all(runtime.engine)
    users = seed(runtime.engine)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        sessions = {
            role: issue_session(u, users[role]) for role in ("author", "outsider")
        }
    application = create_app(config)
    application.state.runtime = runtime
    try:
        with TestClient(application, raise_server_exceptions=True) as client:

            def request(role, method, path, *, key=None, **kwargs):
                token = sessions[role]
                client.cookies.clear()
                client.cookies.set("haejwo_session", token)
                headers = {"Origin": config.origin}
                if method != "GET":
                    headers.update(
                        {
                            "X-CSRF-Token": csrf(config.session_secret, token),
                            "Idempotency-Key": key or str(uuid4()),
                        }
                    )
                return client.request(method, path, headers=headers, **kwargs)

            yield runtime, users, request
    finally:
        runtime.telemetry.shutdown()
        runtime.engine.dispose()


def _originals():
    schema = mapped_schema({"title": "개인 양식", "sections": ["summary"]})
    return {
        "metadata": (None, json.dumps(schema, ensure_ascii=False)),
        "markdown": ("template.md", "작성 기준".encode(), "text/markdown"),
        "docx": (
            "template.docx",
            template_docx(),
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ),
    }


def _expire_personal_original(runtime, template_id, *, cleanup):
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        asset = u.one(
            "report_template_assets", template_id=template_id, asset_role="markdown"
        )
        u.change(
            "file_refs",
            {"id": asset["file_ref_id"]},
            expires_at=u.timestamp - timedelta(seconds=1),
        )
        if cleanup:
            expire_due(u, runtime)


def _wait_for_lock(engine, blocker, *, timeout):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        with engine.connect() as connection:
            blocked = connection.execute(
                sa.text(
                    "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                    "WHERE :blocker = ANY(pg_blocking_pids(pid)))"
                ),
                {"blocker": blocker},
            ).scalar_one()
        if blocked:
            return
        Event().wait(0.01)
    pytest.fail("다른 트랜잭션의 잠금 대기를 확인하지 못했습니다.")


@pytest.mark.parametrize("cleanup", [False, True])
def test_원본이만료된개인양식은_새업무와새예약에선택할수없다(
    personal_template_case, cleanup
):
    runtime, _, request = personal_template_case
    response = request("author", "POST", "/api/v1/templates/mine", files=_originals())
    assert response.status_code == 200, response.json()
    template_id = response.json()["data"]["id"]
    _expire_personal_original(runtime, template_id, cleanup=cleanup)

    dashboard = request("author", "GET", "/api/v1/dashboard")
    assert dashboard.status_code == 200, dashboard.json()
    assert template_id not in {
        item["id"] for item in dashboard.json()["data"]["templates"]
    }

    started = request(
        "author",
        "POST",
        "/api/v1/workflows",
        json={"template_id": template_id, "input_modes": ["direct"], "source_ids": []},
    )
    assert started.status_code == 404, started.json()
    assert started.json()["error"]["code"] == "RESOURCE_NOT_FOUND"

    scheduled = request(
        "author",
        "POST",
        "/api/v1/schedules",
        json={
            "frequency": "daily",
            "timezone": "UTC",
            "local_time": "09:00",
            "period_rule": {},
            "enabled": True,
            "defaults": {
                "template_id": template_id,
                "recipients": [],
                "input_source_ids": [],
                "output_source_ids": [],
                "input_modes": ["direct"],
            },
        },
    )
    assert scheduled.status_code == 404, scheduled.json()
    assert scheduled.json()["error"]["code"] == "RESOURCE_NOT_FOUND"


@pytest.mark.parametrize("cleanup", [False, True])
def test_원본이만료된개인양식은_다시활성화할수없다(personal_template_case, cleanup):
    runtime, _, request = personal_template_case
    response = request("author", "POST", "/api/v1/templates/mine", files=_originals())
    assert response.status_code == 200, response.json()
    template_id = response.json()["data"]["id"]
    _expire_personal_original(runtime, template_id, cleanup=cleanup)
    path = f"/api/v1/templates/mine/{template_id}"
    assert request("author", "PATCH", path, json={"enabled": False}).status_code == 200
    rejected = request("author", "PATCH", path, json={"enabled": True})
    assert rejected.status_code == 409, rejected.json()
    assert rejected.json()["error"]["code"] == "INVALID_STATE"


@pytest.mark.parametrize("cleanup", [False, True])
def test_활성화요청의_재전송도_만료된원본을다시검사한다(
    personal_template_case, cleanup
):
    runtime, _, request = personal_template_case
    response = request("author", "POST", "/api/v1/templates/mine", files=_originals())
    assert response.status_code == 200, response.json()
    template_id = response.json()["data"]["id"]
    path = f"/api/v1/templates/mine/{template_id}"
    assert request("author", "PATCH", path, json={"enabled": False}).status_code == 200
    key = str(uuid4())
    activated = request("author", "PATCH", path, key=key, json={"enabled": True})
    assert activated.status_code == 200, activated.json()
    _expire_personal_original(runtime, template_id, cleanup=cleanup)
    replay = request("author", "PATCH", path, key=key, json={"enabled": True})
    assert replay.status_code == 409, replay.json()
    assert replay.json()["error"]["code"] == "INVALID_STATE"


def test_원본만료정리는_해당양식만비활성화한다(personal_template_case):
    runtime, users, request = personal_template_case
    response = request("author", "POST", "/api/v1/templates/mine", files=_originals())
    other = request("outsider", "POST", "/api/v1/templates/mine", files=_originals())
    assert response.status_code == other.status_code == 200
    template_id = response.json()["data"]["id"]
    other_id = other.json()["data"]["id"]
    _expire_personal_original(runtime, template_id, cleanup=True)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("report_templates", template_id)["enabled"] is False
        assert u.get("report_templates", other_id)["enabled"] is True
        assert other_id in {
            item["id"] for item in enabled_templates(u, users["outsider"])
        }


def test_원본삭제확정은_양식을비활성화하고_다시활성화하지못한다(personal_template_case):
    runtime, users, request = personal_template_case
    response = request("author", "POST", "/api/v1/templates/mine", files=_originals())
    assert response.status_code == 200, response.json()
    template_id = response.json()["data"]["id"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        asset = u.one(
            "report_template_assets", template_id=template_id, asset_role="markdown"
        )
        file_ref_id = asset["file_ref_id"]
    preview = request(
        "author",
        "POST",
        "/api/v1/deletions/preview",
        json={
            "target_kind": "file_ref",
            "target_id": file_ref_id,
            "scope": "source_only",
        },
    )
    assert preview.status_code == 200, preview.json()
    impact = preview.json()["data"]
    confirmed = request(
        "author",
        "POST",
        f"/api/v1/deletions/{impact['id']}/confirm",
        json={
            "confirmed": True,
            "remember_scope": False,
            "impact_digest": impact["impact_digest"],
        },
    )
    assert confirmed.status_code == 202, confirmed.json()
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("report_templates", template_id)["enabled"] is False
        assert template_if_enabled(u, template_id, users["author"]) is None
    rejected = request(
        "author",
        "PATCH",
        f"/api/v1/templates/mine/{template_id}",
        json={"enabled": True},
    )
    assert rejected.status_code == 409, rejected.json()


@pytest.mark.parametrize("damage", ["missing", "inaccessible", "blob", "hash"])
def test_원본관계가유효하지않은개인양식은_선택과활성화를막는다(
    personal_template_case, damage
):
    runtime, users, request = personal_template_case
    response = request("author", "POST", "/api/v1/templates/mine", files=_originals())
    assert response.status_code == 200, response.json()
    template_id = response.json()["data"]["id"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        asset = u.one(
            "report_template_assets", template_id=template_id, asset_role="docx"
        )
        ref = u.get("file_refs", asset["file_ref_id"])
        if damage == "missing":
            u.remove("report_template_assets", id=asset["id"])
        elif damage == "inaccessible":
            u.change("file_refs", {"id": ref["id"]}, access_state="inaccessible")
        elif damage == "blob":
            u.change("file_blobs", {"id": ref["blob_id"]}, state="purge_pending")
        else:
            u.change("report_template_assets", {"id": asset["id"]}, sha256="0" * 64)
        assert template_if_enabled(u, template_id, users["author"]) is None
    rejected = request(
        "author",
        "PATCH",
        f"/api/v1/templates/mine/{template_id}",
        json={"enabled": True},
    )
    assert rejected.status_code == 409, rejected.json()
    assert rejected.json()["error"]["code"] == "INVALID_STATE"


def test_원본만료된예약회차는_시작하지않고_다른업무를막지않는다(personal_template_case):
    runtime, users, request = personal_template_case
    response = request("author", "POST", "/api/v1/templates/mine", files=_originals())
    assert response.status_code == 200, response.json()
    template_id = response.json()["data"]["id"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        created = u.timestamp.replace(hour=8, minute=0, second=0, microsecond=0)
        u.timestamp = created
        schedule = workflow.create_schedule(
            u,
            users["author"],
            {
                "frequency": "daily",
                "timezone": "UTC",
                "local_time": "09:00",
                "period_rule": {},
                "enabled": True,
                "defaults": {
                    "input_modes": ["direct"],
                    "input_source_ids": [],
                    "template_id": template_id,
                },
            },
            {},
            {},
            None,
        )
        u.timestamp = created + timedelta(hours=2)
        workflow.register_occurrences(u)
        occurrence = u.one("schedule_occurrences", schedule_id=schedule["id"])
        asset = u.one(
            "report_template_assets", template_id=template_id, asset_role="docx"
        )
        u.change(
            "file_refs",
            {"id": asset["file_ref_id"]},
            expires_at=u.clock() - timedelta(seconds=1),
        )
        workflow.activate_occurrences(
            u, None, lambda *_: False, lambda *_: None, lambda *_: None
        )
        assert u.one("workflows", occurrence_id=occurrence["id"]) is None
        assert u.get("schedule_occurrences", occurrence["id"])["status"] == "queued"
        assert not workflow.eligible_queued_occurrences(u, users["author"])
        public_template = u.one("report_templates", owner_id=None, enabled=True)
    started = request(
        "author",
        "POST",
        "/api/v1/workflows",
        json={
            "template_id": public_template["id"],
            "input_modes": ["direct"],
            "source_ids": [],
        },
    )
    assert started.status_code == 201, started.json()


def test_예약실행이사용자잠금을기다리는동안_원본이만료되면_시작하지않는다(
    personal_template_case,
):
    runtime, users, request = personal_template_case
    response = request("author", "POST", "/api/v1/templates/mine", files=_originals())
    assert response.status_code == 200, response.json()
    template_id = response.json()["data"]["id"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        schedule = workflow.create_schedule(
            u,
            users["author"],
            {
                "frequency": "daily",
                "timezone": "UTC",
                "local_time": "09:00",
                "period_rule": {},
                "enabled": True,
                "defaults": {
                    "input_modes": ["direct"],
                    "input_source_ids": [],
                    "template_id": template_id,
                },
            },
            {},
            {},
            None,
        )
        occurrence = u.add(
            "schedule_occurrences",
            schedule_id=schedule["id"],
            scheduled_at=u.timestamp - timedelta(minutes=1),
            timezone="UTC",
            period_start=u.timestamp - timedelta(days=1),
            period_end=u.timestamp - timedelta(minutes=1),
            registration_order=1,
            status="queued",
            schedule_version=1,
        )
        asset = u.one(
            "report_template_assets", template_id=template_id, asset_role="docx"
        )
    worker_started = Event()

    def activate():
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            worker_started.set()
            workflow.activate_occurrences(
                u, None, lambda *_: False, lambda *_: None, lambda *_: None
            )

    with ThreadPoolExecutor(max_workers=1) as pool:
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            u.lock_users(users["author"])
            blocker = connection.execute(
                sa.text("SELECT pg_backend_pid()")
            ).scalar_one()
            expires_at = connection.execute(
                sa.text("SELECT clock_timestamp() + interval '3 seconds'")
            ).scalar_one()
            u.change("file_refs", {"id": asset["file_ref_id"]}, expires_at=expires_at)
            future = pool.submit(activate)
            assert worker_started.wait(timeout=5)
            _wait_for_lock(runtime.engine, blocker, timeout=2)
            assert (
                connection.execute(sa.select(sa.func.clock_timestamp())).scalar_one()
                < expires_at
            )
            connection.execute(
                sa.text(
                    "SELECT pg_sleep(GREATEST(EXTRACT(EPOCH FROM "
                    "(:deadline - clock_timestamp())), 0) + 0.05)"
                ),
                {"deadline": expires_at},
            )
        future.result(timeout=10)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.one("workflows", occurrence_id=occurrence["id"]) is None
        assert u.get("schedule_occurrences", occurrence["id"])["status"] == "queued"


def test_양식선택과_원본만료정리가겹쳐도_교착되지않는다(personal_template_case):
    runtime, users, request = personal_template_case
    response = request("author", "POST", "/api/v1/templates/mine", files=_originals())
    assert response.status_code == 200, response.json()
    template_id = response.json()["data"]["id"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        public = u.one("report_templates", owner_id=None, enabled=True)
        config = {
            "frequency": "daily",
            "timezone": "UTC",
            "local_time": "09:00",
            "period_rule": {},
            "enabled": False,
            "defaults": {
                "input_modes": ["direct"],
                "input_source_ids": [],
                "template_id": public["id"],
            },
        }
        schedule = workflow.create_schedule(u, users["author"], config, {}, {}, None)
        occurrence = u.add(
            "schedule_occurrences",
            schedule_id=schedule["id"],
            scheduled_at=u.timestamp - timedelta(minutes=1),
            timezone="UTC",
            period_start=u.timestamp - timedelta(days=1),
            period_end=u.timestamp - timedelta(minutes=1),
            registration_order=1,
            status="queued",
            schedule_version=1,
        )
        asset = u.one(
            "report_template_assets", template_id=template_id, asset_role="docx"
        )
    cleaning = Event()

    def expire():
        with runtime.engine.begin() as connection:
            connection.execute(sa.text("SET LOCAL statement_timeout = '5s'"))
            u = UnitOfWork(connection)
            u.change(
                "file_refs",
                {"id": asset["file_ref_id"]},
                expires_at=u.timestamp - timedelta(seconds=1),
            )
            cleaning.set()
            expire_due(u, runtime)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with runtime.engine.begin() as connection:
            connection.execute(sa.text("SET LOCAL statement_timeout = '5s'"))
            u = UnitOfWork(connection)
            u.lock_users(users["author"])
            blocker = connection.execute(
                sa.text("SELECT pg_backend_pid()")
            ).scalar_one()
            future = pool.submit(expire)
            assert cleaning.wait(timeout=5)
            _wait_for_lock(runtime.engine, blocker, timeout=5)
            workflow.update_schedule(
                u,
                users["author"],
                {
                    "expected_schedule_version": 1,
                    "config": {
                        **config,
                        "defaults": {**config["defaults"], "template_id": template_id},
                    },
                    "apply_template_to_pending": True,
                },
                {"schedule_id": schedule["id"]},
                {},
                None,
            )
        future.result(timeout=10)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        row = u.get("schedule_occurrences", occurrence["id"])
        assert row["template_override_id"] == template_id
        assert workflow.occurrence_dto(u, row)["template_action_required"] is True


def test_원본만료정리는_이미시작한업무의_고정양식버전을보존한다(personal_template_case):
    runtime, _, request = personal_template_case
    response = request("author", "POST", "/api/v1/templates/mine", files=_originals())
    assert response.status_code == 200, response.json()
    template_id = response.json()["data"]["id"]
    key = str(uuid4())
    body = {"template_id": template_id, "input_modes": ["direct"], "source_ids": []}
    started = request(
        "author",
        "POST",
        "/api/v1/workflows",
        key=key,
        json=body,
    )
    assert started.status_code == 201, started.json()
    run_id = started.json()["data"]["run"]["id"]
    _expire_personal_original(runtime, template_id, cleanup=True)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("workflow_runs", run_id)["template_id"] == template_id
        assert u.get("report_templates", template_id)["enabled"] is False
    replay = request("author", "POST", "/api/v1/workflows", key=key, json=body)
    assert replay.status_code == 201, replay.json()
    assert replay.json()["data"]["run"]["id"] == run_id


def test_개인양식의_등록_재전송_새버전_사용중지는_소유자에게만허용된다(
    personal_template_case,
):
    runtime, users, request = personal_template_case
    key = str(uuid4())
    first = request(
        "author", "POST", "/api/v1/templates/mine", key=key, files=_originals()
    )
    assert first.status_code == 200, first.json()
    template = first.json()["data"]
    assert set(template) == {
        "id",
        "template_key",
        "version",
        "title",
        "schema",
        "enabled",
    }
    assert template["version"] == 1
    assert template["enabled"] is True
    assert "x-docx-mapping" not in template["schema"]
    retry = request(
        "author", "POST", "/api/v1/templates/mine", key=key, files=_originals()
    )
    assert retry.status_code == 200, retry.json()
    assert retry.json()["data"]["id"] == template["id"]
    assert retry.json()["data"]["enabled"] is True
    listed = request("author", "GET", "/api/v1/templates/mine")
    assert listed.status_code == 200, listed.json()
    assert [item["id"] for item in listed.json()["data"]["items"]] == [template["id"]]
    assert listed.json()["data"]["items"][0]["enabled"] is True
    outsider_list = request("outsider", "GET", "/api/v1/templates/mine")
    assert outsider_list.status_code == 200, outsider_list.json()
    assert outsider_list.json()["data"]["items"] == []

    path = f"/api/v1/templates/mine/{template['id']}"
    assert_error(
        request("outsider", "POST", path + "/versions", files=_originals()),
        404,
        "RESOURCE_NOT_FOUND",
    )
    assert (
        request("outsider", "PATCH", path, json={"enabled": False}).status_code == 404
    )
    version_key = str(uuid4())
    second = request(
        "author", "POST", path + "/versions", key=version_key, files=_originals()
    )
    assert second.status_code == 200, second.json()
    assert second.json()["data"]["version"] == 2
    assert second.json()["data"]["enabled"] is True
    assert second.json()["data"]["template_key"] == template["template_key"]
    version_conflict = request(
        "author",
        "POST",
        path + "/versions",
        key=version_key,
        params={"conflict_probe": "different-request"},
        files=_originals(),
    )
    assert_error(version_conflict, 409, "IDEMPOTENCY_CONFLICT")
    paused = request("author", "PATCH", path, json={"enabled": False})
    assert paused.status_code == 200, paused.json()
    assert paused.json()["data"]["enabled"] is False
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("report_templates", template["id"])["enabled"] is False
        assert template["id"] not in {
            item["id"] for item in enabled_templates(u, users["author"])
        }
        assert second.json()["data"]["id"] in {
            item["id"] for item in enabled_templates(u, users["author"])
        }


def test_만료정리전에도_개인양식목록은_사용불가를표시한다(personal_template_case):
    runtime, _, request = personal_template_case
    response = request("author", "POST", "/api/v1/templates/mine", files=_originals())
    assert response.status_code == 200, response.json()
    template_id = response.json()["data"]["id"]
    _expire_personal_original(runtime, template_id, cleanup=False)
    listed = request("author", "GET", "/api/v1/templates/mine")
    assert listed.status_code == 200, listed.json()
    assert listed.json()["data"]["items"][0]["enabled"] is False


@pytest.mark.parametrize("grant_role", ["review", "recipient"])
@pytest.mark.parametrize("asset_role", ["markdown", "docx"])
def test_개인양식원본은_타인에게파일권한이잘못생겨도_소유자만다운로드한다(
    personal_template_case,
    grant_role,
    asset_role,
):
    runtime, users, request = personal_template_case
    response = request("author", "POST", "/api/v1/templates/mine", files=_originals())
    assert response.status_code == 200, response.json()
    template_id = response.json()["data"]["id"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        asset = u.one(
            "report_template_assets", template_id=template_id, asset_role=asset_role
        )
        ref = u.get("file_refs", asset["file_ref_id"])
        work = u.add("workflows", owner_id=users["author"], start_key=str(uuid4()))
        u.add(
            "review_assignments",
            workflow_id=work["id"],
            reviewer_id=users["outsider"],
            assigned_by=users["author"],
            assigned_at=u.timestamp,
        )
        role = (
            f"review:{work['id']}" if grant_role == "review" else f"recipient:{uuid4()}"
        )
        with pytest.raises(AppError) as denied:
            grant(u, ref, users["outsider"], role)
        assert denied.value.info["code"] == "RESOURCE_NOT_FOUND"
        # 이미 잘못 저장된 권한이 있더라도 다운로드 시 다시 차단한다.
        u.add(
            "resource_grants",
            resource_kind="file_ref",
            resource_id=ref["id"],
            user_id=users["outsider"],
            role=role,
            scope={},
            valid_until=ref["expires_at"],
            expires_at=ref["expires_at"],
        )
    path = f"/api/v1/files/{ref['id']}"
    owner = request("author", "GET", path)
    assert owner.status_code == 200
    if asset_role == "markdown":
        assert owner.content == "작성 기준".encode()
    else:
        assert owner.content.startswith(b"PK")
    other = request("outsider", "GET", path)
    assert other.status_code == 404, f"status={other.status_code}"
    assert other.json()["error"]["code"] == "RESOURCE_NOT_FOUND"


def test_공유하지않은개인문서는_타인의조회와변경을http에서차단한다(
    personal_template_case,
):
    runtime, users, request = personal_template_case
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        document = u.add(
            "documents",
            owner_id=users["author"],
            source_id=None,
            external_id=None,
            title="개인 문서",
            latest_version_id=None,
            tracked=False,
        )
        version_id = str(uuid4())
        ref = create_ref(
            u,
            runtime.storage,
            users["author"],
            "source",
            version_id,
            "personal.txt",
            "text/plain",
            b"private test document",
        )
        other_ref = create_ref(
            u,
            runtime.storage,
            users["author"],
            "source",
            str(uuid4()),
            "other.txt",
            "text/plain",
            b"other private document",
        )
        u.add(
            "document_versions",
            id=version_id,
            owner_id=users["author"],
            document_id=document["id"],
            version_no=1,
            parent_version_id=None,
            source_version_ref=None,
            file_ref_id=ref["id"],
            extraction_version="test",
            extracted_text="private test document",
            extraction_metadata={},
            source_modified_at=None,
        )
        u.change("documents", {"id": document["id"]}, latest_version_id=version_id)
    document_path = f"/api/v1/documents/{document['id']}"
    file_path = f"/api/v1/files/{ref['id']}"
    owner_versions = request("author", "GET", document_path + "/versions")
    assert owner_versions.status_code == 200, owner_versions.json()
    assert request("author", "GET", file_path).content == b"private test document"
    listing = request("outsider", "GET", "/api/v1/documents", params={"q": "개인 문서"})
    assert listing.status_code == 200, listing.json()
    assert document["id"] not in {row["id"] for row in listing.json()["data"]["items"]}
    denied = [
        request("outsider", "GET", document_path + "/versions"),
        request(
            "outsider",
            "GET",
            document_path + "/diff",
            params={"left_id": version_id, "right_id": version_id},
        ),
        request("outsider", "GET", file_path),
        request(
            "outsider", "PATCH", document_path + "/tracking", json={"tracked": True}
        ),
        request(
            "outsider",
            "POST",
            document_path + "/restore",
            json={"source_version_id": version_id, "expected_latest_id": version_id},
        ),
    ]
    assert [response.status_code for response in denied] == [404] * len(denied)
    assert all(
        response.json()["error"]["code"] == "RESOURCE_NOT_FOUND" for response in denied
    )
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        work = u.add("workflows", owner_id=users["author"], start_key=str(uuid4()))
        u.add(
            "review_assignments",
            workflow_id=work["id"],
            reviewer_id=users["outsider"],
            assigned_by=users["author"],
            assigned_at=u.timestamp,
        )
        grant(u, ref, users["outsider"], f"review:{work['id']}")
    shared_versions = request("outsider", "GET", document_path + "/versions")
    assert shared_versions.status_code == 200, shared_versions.json()
    assert request("outsider", "GET", file_path).content == b"private test document"
    assert (
        request("outsider", "GET", f"/api/v1/files/{other_ref['id']}").status_code
        == 404
    )
    with runtime.engine.begin() as connection:
        revoke_review_grants(UnitOfWork(connection), users["outsider"], work["id"])
    assert request("outsider", "GET", document_path + "/versions").status_code == 404
    assert request("outsider", "GET", file_path).status_code == 404


def test_파일검증_후_메타데이터가_바뀌면_다운로드를_차단한다(
    personal_template_case, monkeypatch
):
    runtime, users, request = personal_template_case
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        ref = create_ref(
            unit_of_work,
            runtime.storage,
            users["author"],
            "source",
            str(uuid4()),
            "personal.txt",
            "text/plain",
            b"private test document",
        )
    fetch_refs = app_main.fetch_refs

    def change_after_fetch(storage, snapshots):
        verified = fetch_refs(storage, snapshots)
        with runtime.engine.begin() as connection:
            UnitOfWork(connection).change(
                "file_blobs", {"id": ref["blob_id"]}, sha256="0" * 64
            )
        return verified

    monkeypatch.setattr(app_main, "fetch_refs", change_after_fetch)
    response = request("author", "GET", f"/api/v1/files/{ref['id']}")
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "INVALID_STATE"
    assert "private test document" not in response.text


def test_삭제범위의_관계를_확인할수없으면_미리보기를_차단한다(
    personal_template_case, monkeypatch
):
    runtime, users, request = personal_template_case
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        document = unit_of_work.add(
            "documents", owner_id=users["author"], title="삭제 대상", tracked=False
        )
        existing = unit_of_work.rows("deletion_tasks", requested_by=users["author"])
    monkeypatch.setattr(
        deletion,
        "expand",
        lambda *_: {("unknown_relation", str(uuid4())): {"id": str(uuid4())}},
    )
    response = request(
        "author",
        "POST",
        "/api/v1/deletions/preview",
        json={
            "target_kind": "document",
            "target_id": document["id"],
            "scope": "source_only",
        },
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "INVALID_STATE"
    with runtime.engine.begin() as connection:
        assert (
            UnitOfWork(connection).rows("deletion_tasks", requested_by=users["author"])
            == existing
        )


def test_예약의_양식재선택은_http에서_동의한미실행회차만변경한다(
    personal_template_case,
):
    runtime, _, request = personal_template_case
    personal = request("author", "POST", "/api/v1/templates/mine", files=_originals())
    other = request("outsider", "POST", "/api/v1/templates/mine", files=_originals())
    assert personal.status_code == other.status_code == 200
    template_id = personal.json()["data"]["id"]
    config = {
        "frequency": "daily",
        "timezone": "UTC",
        "local_time": "09:00",
        "period_rule": {},
        "enabled": True,
        "defaults": {
            "template_id": template_id,
            "recipients": [],
            "input_source_ids": [],
            "output_source_ids": [],
            "input_modes": ["direct"],
        },
    }
    schedule_key = str(uuid4())
    created = request(
        "author", "POST", "/api/v1/schedules", json=config, key=schedule_key
    )
    assert created.status_code == 201, created.json()
    schedule_conflict = request(
        "author",
        "POST",
        "/api/v1/schedules",
        json={**config, "frequency": "weekly"},
        key=schedule_key,
    )
    assert_error(schedule_conflict, 409, "IDEMPOTENCY_CONFLICT")
    schedule_id = created.json()["data"]["id"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        occurrence = u.add(
            "schedule_occurrences",
            schedule_id=schedule_id,
            scheduled_at=u.timestamp - timedelta(minutes=1),
            timezone="UTC",
            period_start=u.timestamp - timedelta(days=1),
            period_end=u.timestamp - timedelta(minutes=1),
            registration_order=100000,
            status="queued",
            schedule_version=1,
        )
        public = u.one("report_templates", owner_id=None, enabled=True)
    _expire_personal_original(runtime, template_id, cleanup=False)
    path = f"/api/v1/schedules/{schedule_id}"

    def occurrence_response():
        response = request("author", "GET", path + "/occurrences")
        assert response.status_code == 200, response.json()
        return next(
            item
            for item in response.json()["data"]["items"]
            if item["id"] == occurrence["id"]
        )

    assert occurrence_response()["template_action_required"] is True
    expired = request(
        "author",
        "PATCH",
        path,
        json={
            "expected_schedule_version": 1,
            "config": config,
            "apply_template_to_pending": True,
        },
    )
    assert expired.status_code == 404, expired.json()
    forbidden_config = {
        **config,
        "defaults": {**config["defaults"], "template_id": other.json()["data"]["id"]},
    }
    denied = request(
        "author",
        "PATCH",
        path,
        json={
            "expected_schedule_version": 1,
            "config": forbidden_config,
            "apply_template_to_pending": True,
        },
    )
    assert denied.status_code == 404, denied.json()
    selected_config = {
        **config,
        "defaults": {**config["defaults"], "template_id": public["id"]},
    }
    changed = request(
        "author",
        "PATCH",
        path,
        json={"expected_schedule_version": 1, "config": selected_config},
    )
    assert changed.status_code == 200, changed.json()
    stale = request(
        "author",
        "PATCH",
        path,
        json={"expected_schedule_version": 1, "config": selected_config},
    )
    assert stale.status_code == 409
    assert stale.json()["error"]["code"] == "SCHEDULE_VERSION_CONFLICT"
    assert occurrence_response()["template_action_required"] is True
    applied = request(
        "author",
        "PATCH",
        path,
        json={
            "expected_schedule_version": 2,
            "config": selected_config,
            "apply_template_to_pending": True,
        },
    )
    assert applied.status_code == 200, applied.json()
    assert occurrence_response()["template_action_required"] is False
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        workflow.activate_occurrences(
            u, None, lambda *_: False, lambda *_: None, lambda *_: None
        )
        work = u.one("workflows", occurrence_id=occurrence["id"])
        assert work is not None
        run = u.one("workflow_runs", workflow_id=work["id"])
        assert run["template_id"] == public["id"]
        assert run["period_start"] == occurrence["period_start"]
        assert run["period_end"] == occurrence["period_end"]


def test_손상된원본은_개인양식이나_저장용량을확정하지않는다(personal_template_case):
    runtime, users, request = personal_template_case
    files = _originals()
    files["markdown"] = ("template.md", b"\xff", "text/markdown")
    response = request("author", "POST", "/api/v1/templates/mine", files=files)
    assert response.status_code == 422, response.json()
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.rows("report_templates", owner_id=users["author"]) == []
        usage = u.one("storage_usage", owner_id=users["author"])
        assert usage is None or usage["used_bytes"] == 0


def test_저장량이부족하면_원본객체를_저장하기전에차단한다(personal_template_case):
    runtime, users, request = personal_template_case
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.add(
            "storage_usage",
            owner_id=users["author"],
            used_bytes=MAX_QUOTA,
            reserved_bytes=0,
        )
    existing = set(runtime.storage.root.iterdir())
    response = request("author", "POST", "/api/v1/templates/mine", files=_originals())
    assert response.status_code == 413, response.json()
    assert response.json()["error"]["code"] == "STORAGE_QUOTA_EXCEEDED"
    assert set(runtime.storage.root.iterdir()) == existing


def test_사용중지된양식의_예약은시작하지않고_이미시작한회차는유지한다(
    personal_template_case,
):
    runtime, users, request = personal_template_case
    response = request("author", "POST", "/api/v1/templates/mine", files=_originals())
    assert response.status_code == 200, response.json()
    template_id = response.json()["data"]["id"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        created = u.timestamp.replace(hour=8, minute=0, second=0, microsecond=0)
        u.timestamp = created
        schedule = workflow.create_schedule(
            u,
            users["author"],
            {
                "frequency": "daily",
                "timezone": "UTC",
                "local_time": "09:00",
                "period_rule": {},
                "enabled": True,
                "defaults": {
                    "input_modes": ["direct"],
                    "input_source_ids": [],
                    "template_id": template_id,
                },
            },
            {},
            {},
            None,
        )
        u.timestamp = created + timedelta(hours=2)
        workflow.register_occurrences(u)
        occurrence = u.one("schedule_occurrences", schedule_id=schedule["id"])
        set_personal_template_enabled(u, users["author"], template_id, False)
        workflow.activate_occurrences(
            u, None, lambda *_: False, lambda *_: None, lambda *_: None
        )
        assert u.one("workflows", occurrence_id=occurrence["id"]) is None
        assert u.get("schedule_occurrences", occurrence["id"])["status"] == "queued"
        set_personal_template_enabled(u, users["author"], template_id, True)
        workflow.activate_occurrences(
            u, None, lambda *_: False, lambda *_: None, lambda *_: None
        )
        started = u.one("workflows", occurrence_id=occurrence["id"])
        run = u.one("workflow_runs", workflow_id=started["id"])
        assert run["template_id"] == template_id
        set_personal_template_enabled(u, users["author"], template_id, False)
        assert u.get("workflow_runs", run["id"])["template_id"] == template_id


def test_사용중지양식의_대기회차가_다른업무시작을막지않는다(personal_template_case):
    runtime, users, request = personal_template_case
    response = request("author", "POST", "/api/v1/templates/mine", files=_originals())
    assert response.status_code == 200
    template_id = response.json()["data"]["id"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        created = u.timestamp.replace(hour=8, minute=0, second=0, microsecond=0)
        u.timestamp = created
        schedule = workflow.create_schedule(
            u,
            users["author"],
            {
                "frequency": "daily",
                "timezone": "UTC",
                "local_time": "09:00",
                "period_rule": {},
                "enabled": True,
                "defaults": {
                    "input_modes": ["direct"],
                    "input_source_ids": [],
                    "template_id": template_id,
                },
            },
            {},
            {},
            None,
        )
        u.timestamp = created + timedelta(hours=2)
        workflow.register_occurrences(u)
        occurrence = u.one("schedule_occurrences", schedule_id=schedule["id"])
        public_template = u.one("report_templates", owner_id=None, enabled=True)
    blocked = request(
        "author",
        "POST",
        "/api/v1/workflows",
        json={
            "template_id": public_template["id"],
            "input_modes": ["direct"],
            "source_ids": [],
        },
    )
    assert blocked.status_code == 409, blocked.json()
    assert blocked.json()["error"]["code"] == "ACTIVE_SLOT_BUSY"
    with runtime.engine.begin() as connection:
        set_personal_template_enabled(
            UnitOfWork(connection), users["author"], template_id, False
        )
    started = request(
        "author",
        "POST",
        "/api/v1/workflows",
        json={
            "template_id": public_template["id"],
            "input_modes": ["direct"],
            "source_ids": [],
        },
    )
    assert started.status_code == 201, started.json()
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("schedule_occurrences", occurrence["id"])["status"] == "queued"
