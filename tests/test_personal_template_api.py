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

from app.bootstrap import Runtime
from app.core.config import Config
from app.main import create_app
from app.modules.auth.service import csrf, issue_session
from app.modules.lifecycle.purge import expire_due
from app.modules.settings.personal_templates import set_personal_template_enabled
from app.modules.settings.service import enabled_templates, template_if_enabled
from app.modules.workflow import service as workflow
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from app.platform.storage.files import MAX_QUOTA
from scripts.seed import seed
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
            expires_at=created - timedelta(seconds=1),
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
    worker_started, poll_delay = Event(), Event()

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
            deadline = monotonic() + 2
            blocked = False
            while monotonic() < deadline:
                with runtime.engine.connect() as other:
                    blocked = other.execute(
                        sa.text(
                            "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                            "WHERE :blocker = ANY(pg_blocking_pids(pid)))"
                        ),
                        {"blocker": blocker},
                    ).scalar_one()
                if blocked:
                    break
                poll_delay.wait(timeout=0.01)
            assert blocked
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
    assert template["version"] == 1
    assert "x-docx-mapping" not in template["schema"]
    retry = request(
        "author", "POST", "/api/v1/templates/mine", key=key, files=_originals()
    )
    assert retry.status_code == 200, retry.json()
    assert retry.json()["data"]["id"] == template["id"]
    listed = request("author", "GET", "/api/v1/templates/mine")
    assert listed.status_code == 200, listed.json()
    assert [item["id"] for item in listed.json()["data"]["items"]] == [template["id"]]
    outsider_list = request("outsider", "GET", "/api/v1/templates/mine")
    assert outsider_list.status_code == 200, outsider_list.json()
    assert outsider_list.json()["data"]["items"] == []

    path = f"/api/v1/templates/mine/{template['id']}"
    assert (
        request("outsider", "POST", path + "/versions", files=_originals()).status_code
        == 404
    )
    assert (
        request("outsider", "PATCH", path, json={"enabled": False}).status_code == 404
    )
    second = request("author", "POST", path + "/versions", files=_originals())
    assert second.status_code == 200, second.json()
    assert second.json()["data"]["version"] == 2
    assert second.json()["data"]["template_key"] == template["template_key"]
    paused = request("author", "PATCH", path, json={"enabled": False})
    assert paused.status_code == 200, paused.json()
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("report_templates", template["id"])["enabled"] is False
        assert template["id"] not in {
            item["id"] for item in enabled_templates(u, users["author"])
        }
        assert second.json()["data"]["id"] in {
            item["id"] for item in enabled_templates(u, users["author"])
        }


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
