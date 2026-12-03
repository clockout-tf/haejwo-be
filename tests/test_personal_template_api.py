"""공식 multipart 계약으로 개인 양식을 등록하고 관리한다."""

import json
from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.bootstrap import Runtime
from app.core.config import Config
from app.main import create_app
from app.modules.auth.service import csrf, issue_session
from app.modules.settings.personal_templates import set_personal_template_enabled
from app.modules.settings.service import enabled_templates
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
