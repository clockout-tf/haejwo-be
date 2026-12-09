"""임시 보고서 편집·검수 경합의 PostgreSQL 회귀 검증."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from email import policy
from email.parser import BytesParser
from hashlib import sha256
from threading import Barrier, Event
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from httpx import Response

from app.bootstrap import COMMAND_KEY, Runtime
from app.core.config import Config
from app.core.contracts import digest
from app.core.exceptions import AppError
from app.main import create_app
from app.modules.auth import oauth
from app.modules.auth.service import csrf, issue_session
from app.modules.delivery.service import owned_effect_job
from app.modules.report import service as report
from app.modules.report.renderer import PdfRenderer
from app.modules.review import service as review
from app.modules.settings.service import initialize, update_settings
from app.modules.workflow import register_job
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from app.platform.observability import Telemetry
from app.platform.storage.files import LocalStorage, create_ref
from app.use_cases import (
    dashboard_flow,
    input_flow,
    reminder_flow,
    report_flow,
    review_flow,
    transcription_flow,
    workflow_flow,
)
from app.use_cases.review_flow import commit_edit
from app.workers.engine import execute
from tests.api_contract_checks import assert_error, assert_success
from tests.fixtures.pdf_fonts import nanum_font_paths
from tests.fixtures.template_assets import seed_template_assets


def _seed_report(engine, *, create_review=True, storage=None):
    owner_id, reviewer_id = str(uuid4()), str(uuid4())
    workflow_id, run_id, report_id, revision_id = (str(uuid4()) for _ in range(4))
    body = {
        "sections": [
            {
                "id": "summary",
                "order": 1,
                "title": "요약",
                "text": "처음 정식 저장된 내용",
                "source_refs": [],
                "tables": [],
            }
        ],
        "followups": [],
    }
    config = {
        "recipients": [
            {
                "email": "recipient@example.test",
                "address_kind": "to",
                "visible_section_ids": ["summary"],
                "attachment_ref_ids": [],
                "recipient_role": "recipient",
                "required_recipient": True,
                "visible_followup_keys": [],
                "visible_assignee_keys": [],
                "visible_deadline_keys": [],
                "visible_source_ref_keys": [],
                "visible_recipient_emails": [],
            }
        ],
        "attachment_ref_ids": [],
        "output_format": "pdf",
        "output_source_ids": [],
    }
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        for user_id, suffix in ((owner_id, "owner"), (reviewer_id, "reviewer")):
            u.add(
                "users",
                id=user_id,
                google_sub=f"edit-race-{user_id}",
                email=f"{suffix}-{user_id}@example.test",
                display_name=suffix,
                status="active",
                state_version=0,
            )
        initialize(u, owner_id)
        template_id = seed_template_assets(u, storage) if storage is not None else None
        u.add(
            "workflows",
            id=workflow_id,
            owner_id=owner_id,
            start_key=f"edit-race-{workflow_id}",
        )
        u.add(
            "workflow_runs",
            id=run_id,
            workflow_id=workflow_id,
            owner_id=owner_id,
            kind="manual",
            status="editing",
            settings_snapshot={},
            template_id=template_id,
            period_start=u.timestamp,
            period_end=u.timestamp + timedelta(days=365),
            state_version=1,
        )
        u.add(
            "reports",
            id=report_id,
            workflow_id=workflow_id,
            owner_id=owner_id,
            latest_revision_id=None,
            known_max_version=1,
            state_version=1,
        )
        u.add(
            "report_revisions",
            id=revision_id,
            owner_id=owner_id,
            workflow_id=workflow_id,
            report_id=report_id,
            run_id=run_id,
            version_no=1,
            template_id=template_id,
            title="임시 보고서",
            body=body,
            source_refs=[],
            delivery_config=config,
            created_by=owner_id,
        )
        u.change("reports", {"id": report_id}, latest_revision_id=revision_id)
        u.add("active_slots", owner_id=owner_id, run_id=run_id, acquired_at=u.timestamp)
        u.add(
            "review_assignments",
            workflow_id=workflow_id,
            reviewer_id=reviewer_id,
            assigned_by=owner_id,
            assigned_at=u.timestamp,
        )
        old_review = (
            u.add(
                "review_requests",
                revision_id=revision_id,
                workflow_id=workflow_id,
                reviewer_id=reviewer_id,
                status="pending",
                assigned_at=u.timestamp,
                requested_at=u.timestamp,
                config_digest="old-config",
            )
            if create_review
            else None
        )
        edit = report_flow.start_edit(
            u,
            owner_id,
            {"expected_revision_id": revision_id, "observed_review_id": None},
            {"report_id": report_id},
            {},
            SimpleNamespace(config=Config(_env_file=None)),
        )
    return {
        "owner_id": owner_id,
        "reviewer_id": reviewer_id,
        "workflow_id": workflow_id,
        "run_id": run_id,
        "report_id": report_id,
        "revision_id": revision_id,
        "review_id": old_review["id"] if old_review else None,
        "edit_id": edit["id"],
        "body": body,
        "config": config,
    }


def _dirty_draft(engine, seeded):
    draft_body = {
        "sections": [
            {
                "id": "summary",
                "order": 1,
                "title": "요약",
                "text": "작성자가 편집한 최신 내용",
                "source_refs": [],
                "tables": [],
            }
        ],
        "followups": [],
    }
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        row = u.get("edit_sessions", seeded["edit_id"])
        return report.save_draft(
            u,
            seeded["owner_id"],
            {
                "expected_revision_id": seeded["revision_id"],
                "expected_draft_version": row["draft_version"],
                "draft": {
                    "title": "임시 보고서",
                    "body": draft_body,
                    "delivery_config": seeded["config"],
                },
            },
            {"edit_id": seeded["edit_id"]},
            {},
            SimpleNamespace(config=Config(_env_file=None)),
        )


def test_승인_관련_작업은_현재와_이전_검토자까지_잠금_대상으로_수집한다(
    postgres_database_url,
):
    engine = sa.create_engine(postgres_database_url)
    metadata.create_all(engine)
    seeded = _seed_report(engine)
    previous_reviewer = str(uuid4())
    try:
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            u.add(
                "users",
                id=previous_reviewer,
                google_sub=f"previous-reviewer-{previous_reviewer}",
                email=f"{previous_reviewer}@example.test",
                display_name="이전 검토자",
                status="active",
                state_version=0,
            )
            u.add(
                "review_requests",
                revision_id=seeded["revision_id"],
                workflow_id=seeded["workflow_id"],
                reviewer_id=previous_reviewer,
                status="superseded",
                assigned_at=u.timestamp,
                requested_at=u.timestamp,
                config_digest="previous-config",
            )
            expected = {seeded["owner_id"], seeded["reviewer_id"], previous_reviewer}
            for operation, path in (
                ("commitEdit", {"edit_id": seeded["edit_id"]}),
                ("endRun", {"run_id": seeded["run_id"]}),
                ("requestReview", {"report_id": seeded["report_id"]}),
            ):
                assert (
                    review_flow.mutation_users(
                        u, seeded["owner_id"], operation, {}, path
                    )
                    == expected
                )
            with pytest.raises(AppError) as error:
                review_flow.mutation_users(
                    u,
                    previous_reviewer,
                    "commitEdit",
                    {},
                    {"edit_id": seeded["edit_id"]},
                )
            assert error.value.status == 404
    finally:
        engine.dispose()


def test_대시보드의_검토_목록은_현재_검토자_배정만_포함한다(postgres_database_url):
    engine = sa.create_engine(postgres_database_url)
    metadata.create_all(engine)
    seeded = _seed_report(engine)
    try:
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            reviewer = seeded["reviewer_id"]
            before = dashboard_flow.dashboard(u, reviewer)["review_pending"]
            assert [item["id"] for item in before] == [seeded["review_id"]]
            assert before == review.list_reviews(u, reviewer, {}, {}, {}, None)["items"]
            u.remove(
                "review_assignments",
                workflow_id=seeded["workflow_id"],
                reviewer_id=reviewer,
            )
            assert dashboard_flow.dashboard(u, reviewer)["review_pending"] == []
            assert review.list_reviews(u, reviewer, {}, {}, {}, None)["items"] == []
    finally:
        engine.dispose()


def test_수신자_50명은_출력_승인_후_전달_작업을_모두등록한다(
    postgres_database_url, tmp_path
):
    runtime = _runtime(tmp_path / "recipient-cap", postgres_database_url)
    metadata.create_all(runtime.engine)
    seeded = _seed_report(runtime.engine, create_review=False, storage=runtime.storage)
    try:
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            revision = u.get("report_revisions", seeded["revision_id"])
            original = revision["delivery_config"]["recipients"][0]
            recipients = [
                {**original, "email": f"person-{index}@example.test"}
                for index in range(50)
            ]
            config = {**revision["delivery_config"], "recipients": recipients}
            u.change("report_revisions", {"id": revision["id"]}, delivery_config=config)
            u.add(
                "integrations",
                user_id=seeded["owner_id"],
                provider="google",
                account_ref="recipient-cap-google",
                granted_scopes=["gmail_send"],
                encrypted_credentials={"fixture": True},
                status="active",
            )

            report.prepare_job(u, {"target_id": revision["id"]}, runtime)
            outputs = u.rows("report_outputs", revision_id=revision["id"])
            summary, _, _, _ = review.request_review(
                u,
                seeded["owner_id"],
                {
                    "expected_revision_id": revision["id"],
                    "output_ids": [row["id"] for row in outputs],
                },
                {"report_id": seeded["report_id"]},
                {},
                runtime,
            )
            request = u.get("review_requests", summary["id"])
            review_flow.approve(
                u,
                seeded["reviewer_id"],
                {
                    "expected_revision_id": revision["id"],
                    "expected_config_digest": request["config_digest"],
                },
                {"review_id": request["id"]},
                {},
                runtime,
            )
            approval = u.one("approvals", review_request_id=request["id"])
            messages = u.rows("delivery_messages", approval_id=approval["id"])
            send_jobs = [
                job
                for message in messages
                for job in u.rows("jobs", kind="send_message", target_id=message["id"])
            ]
            assert len(outputs) == 51  # full audience plus 50 recipient outputs
            assert len(messages) == len(send_jobs) == 50
            assert {job["status"] for job in send_jobs} == {"pending"}
    finally:
        runtime.engine.dispose()


def test_수신자_51명은_출력과_전달_작업을_등록하지않는다(
    postgres_database_url, tmp_path
):
    runtime = _runtime(tmp_path / "recipient-cap-over", postgres_database_url)
    metadata.create_all(runtime.engine)
    seeded = _seed_report(runtime.engine, storage=runtime.storage)
    try:
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            revision = u.get("report_revisions", seeded["revision_id"])
            original = revision["delivery_config"]["recipients"][0]
            config = {
                **revision["delivery_config"],
                "recipients": [
                    {**original, "email": f"person-{index}@example.test"}
                    for index in range(51)
                ],
            }
            u.change("report_revisions", {"id": revision["id"]}, delivery_config=config)
            with pytest.raises(AppError) as error:
                report.prepare_outputs(
                    u,
                    seeded["owner_id"],
                    {"expected_revision_id": revision["id"]},
                    {"revision_id": revision["id"]},
                    {},
                    runtime,
                )
            assert error.value.info["code"] == "VALIDATION_ERROR"
            assert u.rows("report_outputs", revision_id=revision["id"]) == []
            assert u.rows("jobs", kind="prepare_pdf", target_id=revision["id"]) == []
            assert u.rows("jobs", kind="send_message") == []
    finally:
        runtime.engine.dispose()


def test_정기보고_51명은_최초검수를보존하고_자동출력만_등록하지않는다(
    postgres_database_url, tmp_path
):
    runtime = _runtime(tmp_path / "recipient-cap-scheduled", postgres_database_url)
    metadata.create_all(runtime.engine)
    seeded = _seed_report(runtime.engine, storage=runtime.storage)
    occurrence_id = str(uuid4())
    try:
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            revision = u.get("report_revisions", seeded["revision_id"])
            original = revision["delivery_config"]["recipients"][0]
            config = {
                **revision["delivery_config"],
                "recipients": [
                    {**original, "email": f"person-{index}@example.test"}
                    for index in range(51)
                ],
            }
            u.change("report_revisions", {"id": revision["id"]}, delivery_config=config)
            u.add(
                "schedule_occurrences",
                id=occurrence_id,
                schedule_id=None,
                scheduled_at=u.timestamp,
                timezone="Asia/Seoul",
                period_start=u.timestamp,
                period_end=u.timestamp,
                registration_order=1,
                status="started",
                schedule_version=1,
                template_override_id=None,
                template_override_missing=False,
                started_at=u.timestamp,
            )
            u.change(
                "workflows", {"id": seeded["workflow_id"]}, occurrence_id=occurrence_id
            )
            u.change(
                "workflow_runs",
                {"id": seeded["run_id"]},
                status="checking",
                settings_snapshot={"reviewer_id": seeded["reviewer_id"]},
            )
            job = register_job(
                u,
                "check_report",
                revision["id"],
                seeded["owner_id"],
                workflow_id=seeded["workflow_id"],
                run_id=seeded["run_id"],
            )
            job["ai_adapter_selected"] = True
            report.check_job(u, job, runtime, [])
            check = u.one("report_checks", job_id=job["id"])
            run = u.get("workflow_runs", seeded["run_id"])
            assert check["status"] == "succeeded"
            assert check["kind"] == "initial"
            assert run["status"] == "editing"
            assert u.rows("jobs", kind="prepare_pdf", target_id=revision["id"]) == []
    finally:
        runtime.engine.dispose()


def test_설정의_낮아진_수신자상한은_저장때_적용된다(postgres_database_url):
    engine = sa.create_engine(postgres_database_url)
    metadata.create_all(engine)
    owner_id = str(uuid4())
    app = SimpleNamespace(config=Config(_env_file=None, max_report_recipients=2))
    try:
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            u.add(
                "users",
                id=owner_id,
                google_sub=f"recipient-setting-{owner_id}",
                email=f"{owner_id}@example.test",
                display_name="설정 소유자",
                status="active",
                state_version=0,
            )
            initialize(u, owner_id)
            recipients = [
                {
                    "email": f"person-{index}@example.test",
                    "address_kind": "to",
                    "visible_section_ids": ["summary"],
                    "attachment_ref_ids": [],
                    "recipient_role": "recipient",
                    "required_recipient": True,
                    "visible_followup_keys": [],
                    "visible_assignee_keys": [],
                    "visible_deadline_keys": [],
                    "visible_source_ref_keys": [],
                    "visible_recipient_emails": [],
                }
                for index in range(3)
            ]
            with pytest.raises(AppError) as error:
                update_settings(
                    u,
                    owner_id,
                    {
                        "expected_settings_version": 1,
                        "defaults": {"recipients": recipients},
                    },
                    {},
                    {},
                    app,
                )
            assert error.value.info["code"] == "VALIDATION_ERROR"
            assert u.one("user_settings", user_id=owner_id)["settings_version"] == 1
    finally:
        engine.dispose()


def _runtime(tmp_path, database_url):
    regular, bold = nanum_font_paths()
    config = Config(
        _env_file=None,
        app_env="test",
        use_test_adapters=True,
        cookie_secure=False,
        database_url=database_url,
        document_index_backend="memory",
        storage_dir=tmp_path,
        session_secret="test-secret",
        google_client_id="fixture-client",
        origin="http://testserver",
        pdf_font_regular=regular,
        pdf_font_bold=bold,
    )
    return Runtime(config)


@pytest.fixture
def review_http_case(postgres_database_url, tmp_path):
    runtime = _runtime(tmp_path / "objects", postgres_database_url)
    metadata.create_all(runtime.engine)
    seeded = _seed_report(runtime.engine, create_review=False, storage=runtime.storage)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        report.prepare_job(u, {"target_id": seeded["revision_id"]}, runtime)
        outputs = u.rows("report_outputs", revision_id=seeded["revision_id"])
        full_output = next(
            output for output in outputs if output["audience_key"] == "full"
        )
        ref = u.get("file_refs", full_output["file_ref_id"])
        blob = u.get("file_blobs", ref["blob_id"])
        sessions = {
            role: issue_session(u, seeded[f"{role}_id"])
            for role in ("owner", "reviewer")
        }
        u.add(
            "integrations",
            user_id=seeded["owner_id"],
            provider="google",
            account_ref="review-test-google",
            granted_scopes=["gmail_send"],
            encrypted_credentials={"fixture": True},
            status="active",
        )

    api = create_app(runtime.config)
    api.state.runtime = runtime
    with TestClient(api, raise_server_exceptions=False) as client:

        def post(role: str, path: str, body: dict, key: str) -> Response:
            token = sessions[role]
            client.cookies.set("haejwo_session", token)
            return client.post(
                path,
                json=body,
                headers={
                    "Origin": runtime.config.origin,
                    "X-CSRF-Token": csrf(runtime.config.session_secret, token),
                    "Idempotency-Key": key,
                },
            )

        yield runtime, seeded, outputs, blob, post


@pytest.fixture
def review_list_http_case(review_http_case):
    runtime, seeded, outputs, _, post = review_http_case
    response = post(
        "owner",
        f"/api/v1/reports/{seeded['report_id']}/review-requests",
        {
            "expected_revision_id": seeded["revision_id"],
            "output_ids": [output["id"] for output in outputs],
        },
        "review-list-pending",
    )
    assert response.status_code == 201, response.json()
    pending = response.json()["data"]
    previous_reviewer, outsider = str(uuid4()), str(uuid4())
    review_ids = {"pending": pending["id"]}

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        for user_id in (previous_reviewer, outsider):
            u.add(
                "users",
                id=user_id,
                google_sub=f"review-list-{user_id}",
                email=f"review-list-{user_id}@example.test",
                display_name="검토 목록 테스트",
                status="active",
                state_version=1,
            )
        sessions = {
            "owner": issue_session(u, seeded["owner_id"]),
            "reviewer": issue_session(u, seeded["reviewer_id"]),
            "previous": issue_session(u, previous_reviewer),
            "outsider": issue_session(u, outsider),
        }
        for name, status, reviewer_id in (
            ("approved", "approved", seeded["reviewer_id"]),
            ("rejected", "rejected", seeded["reviewer_id"]),
            ("previous_rejected", "rejected", previous_reviewer),
        ):
            row = u.add(
                "review_requests",
                revision_id=seeded["revision_id"],
                workflow_id=seeded["workflow_id"],
                reviewer_id=reviewer_id,
                status=status,
                assigned_at=u.timestamp,
                requested_at=u.timestamp,
                decided_at=u.timestamp,
                decision_reason={"reason": "테스트", "section_ids": []},
                config_digest=pending["config_digest"],
            )
            for output in outputs:
                u.add(
                    "review_request_outputs",
                    review_request_id=row["id"],
                    output_id=output["id"],
                )
            review_ids[name] = row["id"]

    api = create_app(runtime.config)
    api.state.runtime = runtime
    with TestClient(api, raise_server_exceptions=False) as client:

        def get(role: str, **query: object) -> Response:
            client.cookies.set("haejwo_session", sessions[role])
            return client.get("/api/v1/review-requests", params=query)

        yield runtime, seeded, review_ids, get


def test_검토_목록은_작성자와_검토자_범위와_상태를_구분한다(review_list_http_case):
    _, _, ids, get = review_list_http_case

    default = get("reviewer")
    assert default.status_code == 200, default.json()
    assert [item["id"] for item in default.json()["data"]["items"]] == [ids["pending"]]

    approved = get("reviewer", scope="assigned", status="approved")
    assert approved.status_code == 200, approved.json()
    assert [item["id"] for item in approved.json()["data"]["items"]] == [
        ids["approved"]
    ]

    owned_pending = get("owner", scope="owned")
    assert owned_pending.status_code == 200, owned_pending.json()
    assert [item["id"] for item in owned_pending.json()["data"]["items"]] == [
        ids["pending"]
    ]

    first = get("owner", scope="owned", status="rejected", limit=1)
    assert first.status_code == 200, first.json()
    first_page = first.json()["data"]
    assert len(first_page["items"]) == 1
    assert first_page["next_cursor"]
    second = get(
        "owner",
        scope="owned",
        status="rejected",
        limit=1,
        cursor=first_page["next_cursor"],
    )
    assert second.status_code == 200, second.json()
    second_page = second.json()["data"]
    assert {first_page["items"][0]["id"], second_page["items"][0]["id"]} == {
        ids["rejected"],
        ids["previous_rejected"],
    }
    assert second_page["next_cursor"] is None

    for role, scope in (
        ("outsider", "owned"),
        ("outsider", "assigned"),
        ("reviewer", "owned"),
    ):
        response = get(role, scope=scope, status="approved")
        assert response.status_code == 200, response.json()
        assert response.json()["data"]["items"] == []


def test_검토자_배정이_회수되면_이전_검토_이력도_조회할_수_없다(review_list_http_case):
    runtime, seeded, ids, get = review_list_http_case

    previous = get("previous", scope="assigned", status="rejected")
    assert previous.status_code == 200, previous.json()
    assert previous.json()["data"]["items"] == []

    with runtime.engine.begin() as connection:
        UnitOfWork(connection).remove(
            "review_assignments",
            workflow_id=seeded["workflow_id"],
            reviewer_id=seeded["reviewer_id"],
        )

    for status in ("pending", "approved", "rejected"):
        response = get("reviewer", scope="assigned", status=status)
        assert response.status_code == 200, response.json()
        assert response.json()["data"]["items"] == []

    owned = get("owner", scope="owned", status="approved")
    assert owned.status_code == 200, owned.json()
    assert [item["id"] for item in owned.json()["data"]["items"]] == [ids["approved"]]


def test_검토_요청_http는_검증된_출력을_고정한다(review_http_case):
    runtime, seeded, outputs, blob, post = review_http_case
    path = f"/api/v1/reports/{seeded['report_id']}/review-requests"
    body = {
        "expected_revision_id": seeded["revision_id"],
        "output_ids": [output["id"] for output in outputs],
    }
    object_key = blob["object_key"]
    original = runtime.storage.read(object_key)
    denied = post("reviewer", path, body, "review-denied")
    runtime.storage.put(object_key, original + b"changed")
    invalid = post("owner", path, body, "review-invalid-file")
    runtime.storage.put(object_key, original)
    response = post("owner", path, body, "review-valid")

    assert response.status_code == 201, response.json()
    summary = response.json()["data"]
    assert summary["revision_id"] == seeded["revision_id"]
    assert set(summary["output_ids"]) == set(body["output_ids"])
    assert summary["status"] == "pending"
    assert denied.status_code == 404
    assert invalid.status_code == 422
    assert invalid.json()["error"]["code"] == "INVALID_CONTENT"
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        requests = u.rows("review_requests", revision_id=seeded["revision_id"])
        assert [row["id"] for row in requests] == [summary["id"]]


def test_실제검토요청은_공유한문서근거만_검토자에게허용한다(review_http_case):
    runtime, seeded, _, _, post = review_http_case
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        refs = []
        for title in ("공유 근거", "비공개 문서"):
            document = u.add(
                "documents",
                owner_id=seeded["owner_id"],
                source_id=None,
                external_id=None,
                title=title,
                latest_version_id=None,
                tracked=False,
            )
            version_id = str(uuid4())
            ref = create_ref(
                u,
                runtime.storage,
                seeded["owner_id"],
                "source",
                version_id,
                "source.txt",
                "text/plain",
                title.encode(),
            )
            u.add(
                "document_versions",
                id=version_id,
                owner_id=seeded["owner_id"],
                document_id=document["id"],
                version_no=1,
                parent_version_id=None,
                source_version_ref=None,
                file_ref_id=ref["id"],
                extraction_version="test",
                extracted_text=title,
                extraction_metadata={},
                source_modified_at=None,
            )
            u.change("documents", {"id": document["id"]}, latest_version_id=version_id)
            refs.append((version_id, ref))
        source = {"kind": "document", "version_id": refs[0][0], "locator": "본문"}
        revision = u.get("report_revisions", seeded["revision_id"])
        body = revision["body"]
        body["sections"][0]["source_refs"] = [source]
        u.change(
            "report_revisions", {"id": revision["id"]}, body=body, source_refs=[source]
        )
        u.remove("report_outputs", revision_id=revision["id"])
        report.prepare_job(u, {"target_id": revision["id"]}, runtime)
        outputs = u.rows("report_outputs", revision_id=revision["id"])
        reviewer_session = issue_session(u, seeded["reviewer_id"])
    response = post(
        "owner",
        f"/api/v1/reports/{seeded['report_id']}/review-requests",
        {
            "expected_revision_id": seeded["revision_id"],
            "output_ids": [output["id"] for output in outputs],
        },
        "review-shared-evidence",
    )
    assert response.status_code == 201, response.json()
    application = create_app(runtime.config)
    application.state.runtime = runtime
    with TestClient(application) as client:
        client.cookies.set("haejwo_session", reviewer_session)
        shared = client.get(f"/api/v1/files/{refs[0][1]['id']}")
        private = client.get(f"/api/v1/files/{refs[1][1]['id']}")
        assert shared.status_code == 200
        assert shared.content == "공유 근거".encode()
        assert private.status_code == 404


def test_승인_http는_고정_pdf를_한_번만_자동_전달한다(review_http_case):
    runtime, seeded, outputs, blob, post = review_http_case
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        summary = review_flow.request_review(
            u,
            seeded["owner_id"],
            {
                "expected_revision_id": seeded["revision_id"],
                "output_ids": [output["id"] for output in outputs],
            },
            {"report_id": seeded["report_id"]},
            {},
            runtime,
        )

    path = f"/api/v1/review-requests/{summary['id']}/approve"
    body = {
        "expected_revision_id": seeded["revision_id"],
        "expected_config_digest": summary["config_digest"],
    }
    denied = post("owner", path, body, "approve-denied")
    object_key = blob["object_key"]
    original = runtime.storage.read(object_key)
    runtime.storage.put(object_key, original + b"changed")
    invalid = post("reviewer", path, body, "approve-invalid-file")
    runtime.storage.put(object_key, original)
    response = post("reviewer", path, body, "approve-once")

    assert response.status_code == 201, response.json()
    approval = response.json()["data"]
    assert approval["revision_id"] == seeded["revision_id"]
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "SELF_APPROVAL"
    assert invalid.status_code == 422
    assert invalid.json()["error"]["code"] == "INVALID_CONTENT"

    replay = post("reviewer", path, body, "approve-once")
    assert replay.status_code == 201
    assert replay.json()["data"] == approval
    duplicate = post("reviewer", path, body, "approve-new-key")
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "APPROVAL_ALREADY_DECIDED"

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        rows = u.rows("approvals", review_request_id=summary["id"])
        assert [row["id"] for row in rows] == [approval["id"]]
        full_pdf = u.one(
            "approval_files", approval_id=approval["id"], audience_key="full"
        )
        assert full_pdf["frozen_sha256"] == sha256(original).hexdigest()
        assert full_pdf["frozen_size"] == len(original)
        messages = u.rows("delivery_messages", approval_id=approval["id"])
        [message_id] = approval["delivery_message_ids"]
        assert [row["id"] for row in messages] == [message_id]
        [job] = u.rows("jobs", kind="send_message", target_id=message_id)
        assert job["status"] == "pending"
        delivered_pdf = u.one(
            "approval_files",
            approval_id=approval["id"],
            audience_key=messages[0]["audience_key"],
        )

    assert execute(runtime, job["id"])
    assert not execute(runtime, job["id"])
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("jobs", job["id"])["status"] == "succeeded"
        assert u.get("delivery_messages", message_id)["status"] == "accepted"

    mailbox = runtime.config.storage_dir.parent / "mailbox"
    [mail_file] = mailbox.glob("*.eml")
    assert mail_file.name == f"{message_id}.eml"
    message = BytesParser(policy=policy.default).parsebytes(mail_file.read_bytes())
    [attachment] = message.iter_attachments()
    data = attachment.get_payload(decode=True)
    assert sha256(data).hexdigest() == delivered_pdf["frozen_sha256"]
    assert len(data) == delivered_pdf["frozen_size"]
    with runtime.engine.begin() as connection:
        unit_of_work = UnitOfWork(connection)
        owner = issue_session(unit_of_work, seeded["owner_id"])
        outsider_id = str(uuid4())
        unit_of_work.add(
            "users",
            id=outsider_id,
            google_sub=f"delivery-contract-{outsider_id}",
            email=f"{outsider_id}@example.test",
            display_name="다른 사용자",
            status="active",
            state_version=0,
        )
        outsider = issue_session(unit_of_work, outsider_id)
    app = create_app(runtime.config)
    app.state.runtime = runtime
    with TestClient(app) as client:
        client.cookies.set("haejwo_session", outsider)
        denied = client.get(f"/api/v1/approvals/{approval['id']}/delivery")
        assert denied.status_code == 404
        assert denied.json()["error"]["code"] == "RESOURCE_NOT_FOUND"
        client.cookies.set("haejwo_session", owner)
        status = client.get(f"/api/v1/approvals/{approval['id']}/delivery")
        result = assert_success("/approvals/{approval_id}/delivery", "get", status)
        assert result["aggregate_status"] == "accepted"


def test_미가입_수신자는_가입후_새로운_전달본만_조회한다(review_http_case, monkeypatch):
    import httpx2
    from authlib.jose import jwt

    runtime, seeded, outputs, _, post = review_http_case
    email = seeded["config"]["recipients"][0]["email"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.one("users", email=email) is None
        summary = review_flow.request_review(
            u,
            seeded["owner_id"],
            {
                "expected_revision_id": seeded["revision_id"],
                "output_ids": [output["id"] for output in outputs],
            },
            {"report_id": seeded["report_id"]},
            {},
            runtime,
        )

    response = post(
        "reviewer",
        f"/api/v1/review-requests/{summary['id']}/approve",
        {
            "expected_revision_id": seeded["revision_id"],
            "expected_config_digest": summary["config_digest"],
        },
        str(uuid4()),
    )
    assert response.status_code == 201, response.json()
    approval = response.json()["data"]
    [message_id] = approval["delivery_message_ids"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        job = u.one("jobs", kind="send_message", target_id=message_id)
        assert job is not None
    assert execute(runtime, job["id"])

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        old = u.one("delivery_recipients", message_id=message_id)
        assert old["user_id_at_delivery"] is None
        assert old["membership_fixed_at"] is not None
        assert u.one("receipts", recipient_id=old["id"]) is None
        message = u.get("delivery_messages", message_id)
        assert message["status"] == "accepted"
        old_pdf = u.one(
            "approval_files",
            approval_id=approval["id"],
            audience_key=message["audience_key"],
            role="pdf",
        )

    cache_data = {}

    class Cache:
        def set(self, key, value, **kwargs):
            cache_data[key] = value
            return True

        def get(self, key):
            return cache_data.get(key)

        def getdel(self, key):
            return cache_data.pop(key, None)

    class Provider:
        def protect_credentials(self, values):
            return {"fixture": True}

    class Claims(dict):
        def validate(self):
            pass

    class OAuthResponse:
        status_code = 200

        def __init__(self, body):
            self.body = body

        def json(self):
            return self.body

    signup_app = create_app(runtime.config)
    signup_app.state.runtime = runtime
    with monkeypatch.context() as oauth_stubs:
        runtime.adapters.google = Provider()
        oauth_stubs.setattr(oauth, "redis_client", lambda _: Cache())
        oauth_stubs.setattr(
            httpx2,
            "post",
            lambda *args, **kwargs: OAuthResponse(
                {
                    "id_token": "fixture",
                    "access_token": "fixture",
                    "scope": "openid email profile",
                }
            ),
        )
        oauth_stubs.setattr(
            httpx2, "get", lambda *args, **kwargs: OAuthResponse({"keys": []})
        )
        oauth_stubs.setattr(
            jwt,
            "decode",
            lambda *args, **kwargs: Claims(
                sub=str(uuid4()), email=email, email_verified=True
            ),
        )
        with TestClient(signup_app) as signup_client:
            started = signup_client.post(
                "/api/v1/auth/google/start", json={"requested_scopes": []}
            )
            assert started.status_code == 200, started.json()
            state = parse_qs(
                urlsplit(started.json()["data"]["authorization_url"]).query
            )["state"][0]
            callback = signup_client.get(
                "/api/v1/auth/google/callback",
                params={"state": state, "code": "fixture"},
                follow_redirects=False,
            )
            assert callback.status_code == 303
            token = signup_client.cookies.get("haejwo_session")
            assert token

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        user = u.one("users", email=email)
        assert user is not None and user["status"] == "active"

    client_app = create_app(runtime.config)
    client_app.state.runtime = runtime
    with TestClient(client_app) as client:
        client.cookies.set("haejwo_session", token)
        reports = assert_success(
            "/received-reports",
            "get",
            client.get("/api/v1/received-reports"),
        )
        assert old["id"] not in {item["recipient_id"] for item in reports["items"]}
        path = f"/api/v1/received-reports/{old['id']}"
        assert_error(client.get(path), 404, "RESOURCE_NOT_FOUND")
        headers = {
            "Origin": runtime.config.origin,
            "X-CSRF-Token": csrf(runtime.config.session_secret, token),
        }
        for action in ("view", "confirm"):
            headers["Idempotency-Key"] = str(uuid4())
            assert_error(
                client.post(f"{path}/{action}", json={}, headers=headers),
                404,
                "RESOURCE_NOT_FOUND",
            )
        assert_error(
            client.get(f"/api/v1/files/{old_pdf['file_ref_id']}"),
            404,
            "RESOURCE_NOT_FOUND",
        )

    restored = post(
        "owner",
        f"/api/v1/reports/{seeded['report_id']}/restore",
        {
            "source_version_id": seeded["revision_id"],
            "expected_latest_id": seeded["revision_id"],
        },
        str(uuid4()),
    )
    assert restored.status_code == 201, restored.json()
    new_revision_id = restored.json()["data"]["id"]
    assert new_revision_id != seeded["revision_id"]

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        report.prepare_job(u, {"target_id": new_revision_id}, runtime)
        new_outputs = u.rows("report_outputs", revision_id=new_revision_id)
        new_summary = review_flow.request_review(
            u,
            seeded["owner_id"],
            {
                "expected_revision_id": new_revision_id,
                "output_ids": [output["id"] for output in new_outputs],
            },
            {"report_id": seeded["report_id"]},
            {},
            runtime,
        )

    response = post(
        "reviewer",
        f"/api/v1/review-requests/{new_summary['id']}/approve",
        {
            "expected_revision_id": new_revision_id,
            "expected_config_digest": new_summary["config_digest"],
        },
        str(uuid4()),
    )
    assert response.status_code == 201, response.json()
    new_approval = response.json()["data"]
    [new_message_id] = new_approval["delivery_message_ids"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        new_job = u.one("jobs", kind="send_message", target_id=new_message_id)
    assert execute(runtime, new_job["id"])

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        new_recipient = u.one("delivery_recipients", message_id=new_message_id)
        assert new_recipient["id"] != old["id"]
        assert new_recipient["email"] == old["email"]
        assert new_recipient["user_id_at_delivery"] == user["id"]
        assert u.get("delivery_recipients", old["id"])["user_id_at_delivery"] is None
        assert u.one("receipts", recipient_id=old["id"]) is None
        new_receipt = u.one("receipts", recipient_id=new_recipient["id"])
        assert new_receipt is not None
        assert new_receipt["confirmed_at"] is None

    client_app = create_app(runtime.config)
    client_app.state.runtime = runtime
    with TestClient(client_app) as client:
        client.cookies.set("haejwo_session", token)
        reports = assert_success(
            "/received-reports",
            "get",
            client.get("/api/v1/received-reports"),
        )
        assert {item["recipient_id"] for item in reports["items"]} == {
            new_recipient["id"]
        }
        path = f"/api/v1/received-reports/{new_recipient['id']}"
        received = client.get(path)
        assert received.status_code == 200, received.json()
        pdf_id = received.json()["data"]["pdf"]["id"]
        assert client.get(f"/api/v1/files/{pdf_id}").status_code == 200
        receipt = None
        headers = {
            "Origin": runtime.config.origin,
            "X-CSRF-Token": csrf(runtime.config.session_secret, token),
        }
        for action in ("view", "confirm"):
            headers["Idempotency-Key"] = str(uuid4())
            response = client.post(f"{path}/{action}", json={}, headers=headers)
            receipt = assert_success(
                f"/received-reports/{{recipient_id}}/{action}",
                "post",
                response,
            )
        assert receipt["confirmed_at"] is not None
        assert_error(
            client.get(f"/api/v1/received-reports/{old['id']}"),
            404,
            "RESOURCE_NOT_FOUND",
        )
        old_path = f"/api/v1/received-reports/{old['id']}"
        for action in ("view", "confirm"):
            headers["Idempotency-Key"] = str(uuid4())
            assert_error(
                client.post(f"{old_path}/{action}", json={}, headers=headers),
                404,
                "RESOURCE_NOT_FOUND",
            )
        assert_error(
            client.get(f"/api/v1/files/{old_pdf['file_ref_id']}"),
            404,
            "RESOURCE_NOT_FOUND",
        )

    mailbox = runtime.config.storage_dir.parent / "mailbox"
    assert {path.stem for path in mailbox.glob("*.eml")} == {
        message_id,
        new_message_id,
    }


def test_원본이_없는_기존_양식은_정식_본문을_보존하고_신규_출력을_거절한다(
    postgres_database_url, tmp_path
):
    runtime = _runtime(tmp_path, postgres_database_url)
    metadata.create_all(runtime.engine)
    try:
        seeded = _seed_report(runtime.engine, create_review=False)
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            legacy = u.add(
                "report_templates",
                template_key="legacy-report",
                version=1,
                schema={"title": "기존 양식", "sections": ["summary"]},
                enabled=True,
            )
            revision_id = seeded["revision_id"]
            u.change("report_revisions", {"id": revision_id}, template_id=legacy["id"])
            with pytest.raises(AppError) as blocked:
                report.prepare_job(u, {"target_id": revision_id}, runtime)
            assert blocked.value.info["code"] == "INVALID_STATE"
            assert u.get("report_revisions", revision_id)["body"] == seeded["body"]
            assert u.rows("report_outputs", revision_id=revision_id) == []
    finally:
        runtime.telemetry.shutdown()
        runtime.engine.dispose()


def _draft(text, seeded):
    body = {
        "sections": [
            {
                "id": "summary",
                "order": 1,
                "title": "요약",
                "text": text,
                "source_refs": [],
                "tables": [],
            }
        ],
        "followups": [],
    }
    return {
        "title": "임시 보고서",
        "body": body,
        "delivery_config": seeded["config"],
    }


def test_postgresql_오래된_임시_저장은_최신_초안을_덮어쓰지_않는다(
    postgres_database_url,
):
    engine = sa.create_engine(postgres_database_url)
    metadata.create_all(engine)
    seeded = _seed_report(engine)
    saved = _dirty_draft(engine, seeded)

    with engine.begin() as connection:
        u = UnitOfWork(connection)
        with pytest.raises(AppError) as conflict:
            report.save_draft(
                u,
                seeded["owner_id"],
                {
                    "expected_revision_id": seeded["revision_id"],
                    "expected_draft_version": 0,
                    "draft": {
                        "title": "오래된 탭 내용",
                        "body": seeded["body"],
                        "delivery_config": seeded["config"],
                    },
                },
                {"edit_id": seeded["edit_id"]},
                {},
                SimpleNamespace(config=Config(_env_file=None)),
            )
        latest = u.get("edit_sessions", seeded["edit_id"])

    engine.dispose()
    assert conflict.value.info["code"] == "DRAFT_VERSION_CONFLICT"
    assert saved["draft_version"] == 1
    assert (
        latest["draft_body"]["body"]["sections"][0]["text"]
        == "작성자가 편집한 최신 내용"
    )


def test_postgresql_지정된검토자읽기는유지하고_미지정사용자는차단한다(
    postgres_database_url,
    isolated_redis_url,
    tmp_path,
):
    engine = sa.create_engine(postgres_database_url)
    metadata.create_all(engine)
    seeded = _seed_report(engine)
    app = SimpleNamespace(config=Config(_env_file=None))
    unassigned = str(uuid4())
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        expired_recording = u.add(
            "recordings",
            run_id=seeded["run_id"],
            owner_id=seeded["owner_id"],
            mode="manual",
            codec="pcm_s16le",
            container="wav",
            status="transcribed",
            duration_ms=5000,
            missing_ranges=[],
            expires_at=u.timestamp - timedelta(seconds=1),
        )
        expired_transcript = u.add(
            "transcripts",
            recording_id=expired_recording["id"],
            status="ready",
            model_id="test-model",
            raw_text="만료된 전사",
            corrected_text="만료된 전사",
            segments=[],
            codec_info={},
        )
        recording = u.add(
            "recordings",
            run_id=seeded["run_id"],
            owner_id=seeded["owner_id"],
            mode="manual",
            codec="pcm_s16le",
            container="wav",
            status="transcribed",
            duration_ms=5000,
            missing_ranges=[],
        )
        transcript = u.add(
            "transcripts",
            recording_id=recording["id"],
            status="ready",
            model_id="test-model",
            raw_text="검토자가 확인할 전사",
            corrected_text="검토자가 확인할 전사",
            segments=[],
            codec_info={},
        )
        revision = u.get("report_revisions", seeded["revision_id"])
        body = dict(revision["body"])
        body["sections"] = [
            {
                **body["sections"][0],
                "source_refs": [
                    {
                        "kind": "document",
                        "version_id": str(uuid4()),
                        "locator": "만료된 문서",
                    },
                    {
                        "kind": "transcript",
                        "version_id": str(uuid4()),
                        "locator": "삭제된 전사",
                    },
                    {
                        "kind": "transcript",
                        "version_id": expired_transcript["id"],
                        "locator": "만료된 녹음의 전사",
                    },
                    {
                        "kind": "transcript",
                        "version_id": transcript["id"],
                        "locator": "전사 구간",
                    },
                ],
            }
        ]
        u.change("report_revisions", {"id": revision["id"]}, body=body)
        app.command_key = "reviewer-read"
        workflow = workflow_flow.get_workflow(
            u,
            seeded["reviewer_id"],
            {},
            {"workflow_id": seeded["workflow_id"]},
            {},
            app,
        )
        run = workflow_flow.get_run(
            u,
            seeded["reviewer_id"],
            {},
            {"run_id": seeded["run_id"]},
            {},
            app,
        )
        report_data = report_flow.get_report(
            u,
            seeded["reviewer_id"],
            {},
            {"report_id": seeded["report_id"]},
            {},
            app,
        )
        revision_data = report_flow.get_revision(
            u,
            seeded["reviewer_id"],
            {},
            {"revision_id": seeded["revision_id"]},
            {},
            app,
        )
        inputs = input_flow.list_inputs(
            u,
            seeded["reviewer_id"],
            {},
            {"run_id": seeded["run_id"]},
            {},
            app,
        )
        jobs = workflow_flow.list_jobs(
            u,
            seeded["reviewer_id"],
            {},
            {"run_id": seeded["run_id"]},
            {},
            app,
        )
        transcript_data = transcription_flow.get_transcript(
            u,
            seeded["reviewer_id"],
            {},
            {"transcript_id": transcript["id"]},
            {},
            app,
        )
        preference = reminder_flow.get_preference(
            u,
            seeded["reviewer_id"],
            {},
            {"workflow_id": seeded["workflow_id"]},
            {},
            app,
        )
        with pytest.raises(AppError) as workflow_denied:
            workflow_flow.get_workflow(
                u,
                unassigned,
                {},
                {"workflow_id": seeded["workflow_id"]},
                {},
                app,
            )
        with pytest.raises(AppError) as inputs_denied:
            input_flow.list_inputs(
                u,
                unassigned,
                {},
                {"run_id": seeded["run_id"]},
                {},
                app,
            )
        with pytest.raises(AppError) as jobs_denied:
            workflow_flow.list_jobs(
                u,
                unassigned,
                {},
                {"run_id": seeded["run_id"]},
                {},
                app,
            )
        with pytest.raises(AppError) as transcript_denied:
            transcription_flow.get_transcript(
                u,
                unassigned,
                {},
                {"transcript_id": transcript["id"]},
                {},
                app,
            )
        with pytest.raises(AppError) as input_write_denied:
            input_flow.select_input(
                u,
                seeded["reviewer_id"],
                {"source_kind": "direct", "client_filename": "review.txt"},
                {"run_id": seeded["run_id"]},
                {},
                app,
            )
        with pytest.raises(AppError) as report_denied:
            report_flow.get_report(
                u,
                unassigned,
                {},
                {"report_id": seeded["report_id"]},
                {},
                app,
            )
    config = Config(
        _env_file=None,
        app_env="test",
        use_test_adapters=True,
        cookie_secure=False,
        database_url=postgres_database_url,
        redis_url=isolated_redis_url,
        document_index_backend="memory",
        storage_dir=tmp_path,
        session_secret="test-secret",
        google_client_id="fixture-client",
        origin="http://testserver",
    )
    runtime = SimpleNamespace(config=config, engine=engine, telemetry=Telemetry(config))
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        reviewer_token = issue_session(u, seeded["reviewer_id"])
        searcher_id = str(uuid4())
        searcher = u.add(
            "users",
            id=searcher_id,
            google_sub=f"lookup-searcher-{searcher_id}",
            email=f"{searcher_id}@example.test",
            display_name="검색 전용 사용자",
            nickname="검색전용",
            nickname_key="검색전용",
            status="active",
            state_version=0,
        )
        searcher_token = issue_session(u, searcher["id"])
        unassigned_user = u.add(
            "users",
            google_sub=f"unassigned-{unassigned}",
            email=f"{unassigned}@example.test",
            display_name="미지정 검토자",
            nickname="미배정검토자",
            nickname_key="미배정검토자",
            status="active",
            state_version=0,
        )
        initialize(u, unassigned_user["id"])
    api_app = create_app(config)
    api_app.state.runtime = runtime
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        pending_review = u.get("review_requests", seeded["review_id"])
        review_status_before = pending_review["status"]
        approvals_before = u.rows("approvals", review_request_id=seeded["review_id"])
    with TestClient(api_app) as client:
        client.cookies.set("haejwo_session", searcher_token)
        discovered = client.get(
            "/api/v1/reviewers/lookup", params={"nickname": "미배정검토자"}
        )
        assert discovered.status_code == 200, discovered.json()
        assert discovered.json()["data"]["user_id"] == unassigned_user["id"]
        review_path = f"/api/v1/review-requests/{seeded['review_id']}"
        review_headers = {
            "Origin": config.origin,
            "X-CSRF-Token": csrf(config.session_secret, searcher_token),
            "Idempotency-Key": str(uuid4()),
        }
        approve_as_searcher = client.post(
            f"{review_path}/approve",
            json={
                "expected_revision_id": seeded["revision_id"],
                "expected_config_digest": digest(seeded["config"]),
            },
            headers=review_headers,
        )
        reject_as_searcher = client.post(
            f"{review_path}/reject",
            json={
                "expected_revision_id": seeded["revision_id"],
                "reason": "검색으로 권한을 얻을 수 없음",
                "section_ids": ["summary"],
            },
            headers={**review_headers, "Idempotency-Key": str(uuid4())},
        )
        client.cookies.set("haejwo_session", reviewer_token)
        reviewer_responses = {
            "workflow": client.get(f"/api/v1/workflows/{seeded['workflow_id']}"),
            "inputs": client.get(f"/api/v1/runs/{seeded['run_id']}/inputs"),
            "jobs": client.get(f"/api/v1/runs/{seeded['run_id']}/jobs"),
            "transcript": client.get(f"/api/v1/transcripts/{transcript['id']}"),
            "report": client.get(f"/api/v1/reports/{seeded['report_id']}"),
            "preference": client.get(
                f"/api/v1/workflows/{seeded['workflow_id']}/notification-preferences"
            ),
        }
        write_response = client.post(
            f"/api/v1/runs/{seeded['run_id']}/inputs",
            json={"source_kind": "direct", "client_filename": "review.txt"},
            headers={
                "Origin": runtime.config.origin,
                "X-CSRF-Token": csrf(runtime.config.session_secret, reviewer_token),
                "Idempotency-Key": "reviewer-write-check",
            },
        )
        client.cookies.set("haejwo_session", searcher_token)
        outsider_responses = [
            client.get(f"/api/v1/workflows/{seeded['workflow_id']}"),
            client.get(f"/api/v1/runs/{seeded['run_id']}/inputs"),
            client.get(f"/api/v1/runs/{seeded['run_id']}/jobs"),
            client.get(f"/api/v1/transcripts/{transcript['id']}"),
            client.get(f"/api/v1/reports/{seeded['report_id']}"),
            client.get(
                f"/api/v1/workflows/{seeded['workflow_id']}/notification-preferences"
            ),
        ]
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        pending_review_after = u.get("review_requests", seeded["review_id"])
        approvals_after = u.rows("approvals", review_request_id=seeded["review_id"])
    runtime.engine.dispose()
    engine.dispose()
    assert discovered.status_code == 200, discovered.json()
    assert discovered.json()["data"]["user_id"] == unassigned_user["id"]
    assert_error(approve_as_searcher, 404, "RESOURCE_NOT_FOUND")
    assert_error(reject_as_searcher, 404, "RESOURCE_NOT_FOUND")
    assert pending_review_after["status"] == review_status_before == "pending"
    assert approvals_after == approvals_before
    assert workflow["id"] == seeded["workflow_id"]
    assert run["id"] == seeded["run_id"]
    assert report_data["reviewer_assignment"]["reviewer_id"] == seeded["reviewer_id"]
    assert revision_data["body"]["sections"][0]["source_refs"] == [
        {
            "kind": "transcript",
            "version_id": transcript["id"],
            "locator": "전사 구간",
        }
    ]
    assert inputs["items"] == []
    assert jobs["items"] == []
    assert transcript_data["id"] == transcript["id"]
    assert preference["workflow_id"] == seeded["workflow_id"]
    assert workflow_denied.value.info["code"] == "RESOURCE_NOT_FOUND"
    assert report_denied.value.info["code"] == "RESOURCE_NOT_FOUND"
    assert inputs_denied.value.info["code"] == "RESOURCE_NOT_FOUND"
    assert jobs_denied.value.info["code"] == "RESOURCE_NOT_FOUND"
    assert transcript_denied.value.info["code"] == "RESOURCE_NOT_FOUND"
    assert input_write_denied.value.info["code"] == "RESOURCE_NOT_FOUND"
    assert {
        key: response.status_code for key, response in reviewer_responses.items()
    } == {
        "workflow": 200,
        "inputs": 200,
        "jobs": 200,
        "transcript": 200,
        "report": 200,
        "preference": 200,
    }
    for response in outsider_responses:
        assert_error(response, 404, "RESOURCE_NOT_FOUND")
    assert_error(write_response, 404, "RESOURCE_NOT_FOUND")
    report_sections = reviewer_responses["report"].json()["data"]["current_revision"][
        "body"
    ]["sections"]
    assert report_sections[0]["source_refs"] == [
        {
            "kind": "transcript",
            "version_id": transcript["id"],
            "locator": "전사 구간",
        }
    ]


def test_postgresql_workflow_조회는_만료된_보고서를_숨기고_복원은_조회한다(
    postgres_database_url,
):
    engine = sa.create_engine(postgres_database_url)
    metadata.create_all(engine)
    seeded = _seed_report(engine)
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change(
            "reports",
            {"id": seeded["report_id"]},
            expires_at=u.timestamp - timedelta(seconds=1),
        )
        assert report.report_for_workflow(u, seeded["workflow_id"]) is None
        assert (
            report.report_for_workflow(u, seeded["workflow_id"], live=False)["id"]
            == seeded["report_id"]
        )
    engine.dispose()


def test_postgresql_효과_조회는_만료된_작업을_숨긴다(postgres_database_url):
    engine = sa.create_engine(postgres_database_url)
    metadata.create_all(engine)
    seeded = _seed_report(engine)
    target_id = str(uuid4())
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        job = register_job(
            u,
            "send_message",
            target_id,
            seeded["owner_id"],
            effect_key=f"issue9:live-filter:{uuid4()}",
        )
        assert (
            owned_effect_job(u, seeded["owner_id"], "send_message", target_id)
            == job["id"]
        )
        u.change(
            "jobs",
            {"id": job["id"]},
            expires_at=u.timestamp - timedelta(seconds=1),
        )
        assert (
            owned_effect_job(u, seeded["owner_id"], "send_message", target_id) is None
        )
    engine.dispose()


def test_postgresql_정식_수정은_이전_검토를_대체하고_새_버전을_보존한다(
    postgres_database_url,
):
    engine = sa.create_engine(postgres_database_url)
    metadata.create_all(engine)
    seeded = _seed_report(engine)
    saved = _dirty_draft(engine, seeded)

    with engine.begin() as connection:
        u = UnitOfWork(connection)
        revision = commit_edit(
            u,
            seeded["owner_id"],
            {
                "expected_revision_id": seeded["revision_id"],
                "expected_draft_version": saved["draft_version"],
            },
            {"edit_id": seeded["edit_id"]},
            {},
            SimpleNamespace(config=Config(_env_file=None)),
        )
        report_row = u.get("reports", seeded["report_id"])
        old_review = u.one("review_requests", revision_id=seeded["revision_id"])
        edit = u.get("edit_sessions", seeded["edit_id"])

    engine.dispose()
    assert revision["parent_revision_id"] == seeded["revision_id"]
    assert report_row["latest_revision_id"] == revision["id"]
    assert revision["version_no"] == 2
    assert revision["body"]["sections"][0]["text"] == "작성자가 편집한 최신 내용"
    assert old_review["status"] == "superseded"
    assert edit["status"] == "committed"


def test_postgresql_수정후_새_출력으로_새_버전_검토요청을_완료한다(
    postgres_database_url, tmp_path
):
    engine = sa.create_engine(postgres_database_url)
    metadata.create_all(engine)
    app = SimpleNamespace(
        config=Config(_env_file=None),
        renderer=PdfRenderer(*nanum_font_paths()),
        storage=LocalStorage(tmp_path),
    )
    seeded = _seed_report(engine, storage=app.storage)
    saved = _dirty_draft(engine, seeded)

    with engine.begin() as connection:
        u = UnitOfWork(connection)
        new_revision = commit_edit(
            u,
            seeded["owner_id"],
            {
                "expected_revision_id": seeded["revision_id"],
                "expected_draft_version": saved["draft_version"],
            },
            {"edit_id": seeded["edit_id"]},
            {},
            app,
        )
        old_review = u.get("review_requests", seeded["review_id"])

        report.prepare_job(u, {"target_id": new_revision["id"]}, app)
        output_ids = [
            output["id"]
            for output in u.rows("report_outputs", revision_id=new_revision["id"])
        ]
        new_review, reviewer_id, workflow_id, superseded = review.request_review(
            u,
            seeded["owner_id"],
            {"expected_revision_id": new_revision["id"], "output_ids": output_ids},
            {"report_id": seeded["report_id"]},
            {},
            app,
        )
        saved_review = u.get("review_requests", new_review["id"])
        saved_run = u.get("workflow_runs", seeded["run_id"])
        saved_outputs = u.rows("report_outputs", revision_id=new_revision["id"])

    engine.dispose()
    assert old_review["status"] == "superseded"
    assert saved_review["revision_id"] == new_revision["id"]
    assert saved_review["status"] == "pending"
    assert len(saved_outputs) == 2
    assert {output["id"] for output in saved_outputs} == set(output_ids)
    assert reviewer_id == seeded["reviewer_id"]
    assert workflow_id == seeded["workflow_id"]
    assert superseded == []
    assert saved_run["status"] == "review_pending"


def test_postgresql_미확정_편집이_있으면_새_검토요청을_거절한다(
    postgres_database_url,
):
    engine = sa.create_engine(postgres_database_url)
    metadata.create_all(engine)
    seeded = _seed_report(engine)
    _dirty_draft(engine, seeded)

    with engine.begin() as connection:
        u = UnitOfWork(connection)
        with pytest.raises(AppError) as conflict:
            review.request_review(
                u,
                seeded["owner_id"],
                {"expected_revision_id": seeded["revision_id"], "output_ids": []},
                {"report_id": seeded["report_id"]},
                {},
                SimpleNamespace(config=Config(_env_file=None)),
            )
        requests = u.rows("review_requests", revision_id=seeded["revision_id"])

    engine.dispose()
    assert conflict.value.info["code"] == "UNCOMMITTED_CHANGES"
    assert len(requests) == 1
    assert requests[0]["status"] == "pending"


def test_postgresql_편집과_승인_경합은_이전_검토결과를_적용하지_않는다(
    postgres_database_url,
):
    engine = sa.create_engine(postgres_database_url, pool_size=2, max_overflow=0)
    metadata.create_all(engine)
    seeded = _seed_report(engine)
    saved = _dirty_draft(engine, seeded)
    barrier = Barrier(2)

    def commit_revision():
        barrier.wait()
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            body = {
                "expected_revision_id": seeded["revision_id"],
                "expected_draft_version": saved["draft_version"],
            }
            path = {"edit_id": seeded["edit_id"]}
            participants = review_flow.mutation_users(
                u, seeded["owner_id"], "commitEdit", body, path
            )
            u.lock_users(*participants)
            assert (
                review_flow.mutation_users(
                    u, seeded["owner_id"], "commitEdit", body, path
                )
                <= participants
            )
            return commit_edit(
                u,
                seeded["owner_id"],
                body,
                path,
                {},
                SimpleNamespace(config=Config(_env_file=None)),
            )["id"]

    def request_review_for_old_revision():
        barrier.wait()
        try:
            with engine.begin() as connection:
                u = UnitOfWork(connection)
                body = {
                    "expected_revision_id": seeded["revision_id"],
                    "expected_config_digest": digest(seeded["config"]),
                }
                path = {"review_id": seeded["review_id"]}
                participants = review_flow.mutation_users(
                    u, seeded["reviewer_id"], "approveReport", body, path
                )
                u.lock_users(*participants)
                assert (
                    review_flow.mutation_users(
                        u, seeded["reviewer_id"], "approveReport", body, path
                    )
                    <= participants
                )
                review.approval_context(
                    u,
                    seeded["reviewer_id"],
                    body,
                    path,
                    SimpleNamespace(config=Config(_env_file=None)),
                    lock=True,
                )
        except AppError as error:
            return error.info["code"]
        return "unexpected_review_success"

    with ThreadPoolExecutor(max_workers=2) as pool:
        commit_future = pool.submit(commit_revision)
        review_future = pool.submit(request_review_for_old_revision)
        new_revision_id = commit_future.result(timeout=10)
        review_result = review_future.result(timeout=10)

    with engine.begin() as connection:
        u = UnitOfWork(connection)
        latest = u.get("reports", seeded["report_id"])["latest_revision_id"]
        old_reviews = u.rows("review_requests", revision_id=seeded["revision_id"])
        new_reviews = u.rows("review_requests", revision_id=new_revision_id)
    engine.dispose()

    assert review_result in {"UNCOMMITTED_CHANGES", "APPROVAL_ALREADY_DECIDED"}
    assert latest == new_revision_id
    assert old_reviews[0]["status"] == "superseded"
    assert new_reviews == []


def test_postgresql_재검수_중_초안이_바뀌면_이전_ai_결과를_저장하지_않는다(
    postgres_database_url, tmp_path
):
    runtime = _runtime(tmp_path, postgres_database_url)
    metadata.create_all(runtime.engine)
    seeded = _seed_report(runtime.engine)
    saved = _dirty_draft(runtime.engine, seeded)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        result = report.request_recheck(
            u,
            seeded["owner_id"],
            {
                "revision_id": seeded["revision_id"],
                "section_ids": ["summary"],
                "edit_session_id": seeded["edit_id"],
                "expected_draft_version": saved["draft_version"],
            },
            {"report_id": seeded["report_id"]},
            {},
            runtime,
        )

    waiting_for_ai = Event()
    resume_ai = Event()
    test_adapter = runtime.adapters
    original_check = test_adapter.check

    def delayed_check(body, sources):
        waiting_for_ai.set()
        if not resume_ai.wait(10):
            raise TimeoutError("테스트 AI 응답 대기 시간 초과")
        return original_check(body, sources)

    test_adapter.check = delayed_check
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            worker = pool.submit(execute, runtime, result["job_id"])
            assert waiting_for_ai.wait(10)
            with runtime.engine.begin() as connection:
                u = UnitOfWork(connection)
                report.save_draft(
                    u,
                    seeded["owner_id"],
                    {
                        "expected_revision_id": seeded["revision_id"],
                        "expected_draft_version": saved["draft_version"],
                        "draft": _draft("AI 응답 대기 중 바뀐 최신 초안", seeded),
                    },
                    {"edit_id": seeded["edit_id"]},
                    {},
                    runtime,
                )
            resume_ai.set()
            assert worker.result(timeout=15) is False
    finally:
        resume_ai.set()
        test_adapter.check = original_check

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        job = u.get("jobs", result["job_id"])
        latest = u.get("edit_sessions", seeded["edit_id"])
        checks = u.rows(
            "report_checks",
            edit_session_id=seeded["edit_id"],
            draft_version=saved["draft_version"],
        )
    assert job["status"] == "failed"
    assert latest["draft_version"] == saved["draft_version"] + 1
    assert (
        latest["draft_body"]["body"]["sections"][0]["text"]
        == "AI 응답 대기 중 바뀐 최신 초안"
    )
    assert checks == []

    key_token = COMMAND_KEY.set(str(uuid4()))
    try:
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            retry = report.request_recheck(
                u,
                seeded["owner_id"],
                {
                    "revision_id": seeded["revision_id"],
                    "section_ids": ["summary"],
                    "edit_session_id": seeded["edit_id"],
                    "expected_draft_version": latest["draft_version"],
                },
                {"report_id": seeded["report_id"]},
                {},
                runtime,
            )
    finally:
        COMMAND_KEY.reset(key_token)

    assert retry["job_id"] != result["job_id"]
    assert execute(runtime, retry["job_id"]) is True
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        retried_job = u.get("jobs", retry["job_id"])
        rechecks = u.rows(
            "report_checks",
            edit_session_id=seeded["edit_id"],
            draft_version=latest["draft_version"],
        )
        current = u.get("edit_sessions", seeded["edit_id"])
    runtime.engine.dispose()
    assert retried_job["status"] == "succeeded"
    assert len(rechecks) == 1
    assert rechecks[0]["status"] == "succeeded"
    assert rechecks[0]["kind"] == "recheck"
    assert rechecks[0]["draft_version"] == latest["draft_version"]
    assert current["draft_version"] == latest["draft_version"]


def test_동일_초안버전과_항목의_진행중_재검수는_409로_거부한다(
    postgres_database_url, tmp_path
):
    runtime = _runtime(tmp_path, postgres_database_url)
    metadata.create_all(runtime.engine)
    seeded = _seed_report(runtime.engine, storage=runtime.storage)
    saved = _dirty_draft(runtime.engine, seeded)
    try:
        with runtime.engine.begin() as connection:
            first = report.request_recheck(
                UnitOfWork(connection),
                seeded["owner_id"],
                {
                    "revision_id": seeded["revision_id"],
                    "section_ids": ["summary"],
                    "edit_session_id": seeded["edit_id"],
                    "expected_draft_version": saved["draft_version"],
                },
                {"report_id": seeded["report_id"]},
                {},
                runtime,
            )

        token = COMMAND_KEY.set(str(uuid4()))
        try:
            with pytest.raises(AppError) as error:
                with runtime.engine.begin() as connection:
                    report.request_recheck(
                        UnitOfWork(connection),
                        seeded["owner_id"],
                        {
                            "revision_id": seeded["revision_id"],
                            "section_ids": ["summary", "summary"],
                            "edit_session_id": seeded["edit_id"],
                            "expected_draft_version": saved["draft_version"],
                        },
                        {"report_id": seeded["report_id"]},
                        {},
                        runtime,
                    )
        finally:
            COMMAND_KEY.reset(token)

        assert error.value.status == 409
        with runtime.engine.begin() as connection:
            jobs = UnitOfWork(connection).rows(
                "jobs", owner_id=seeded["owner_id"], kind="check_report"
            )
        assert [job["id"] for job in jobs] == [first["job_id"]]
    finally:
        runtime.engine.dispose()


@pytest.mark.parametrize("choice", ["continue", "stop"])
def test_postgresql_승인이_먼저_끝난_편집경합은_선택에_따라_슬롯을_처리한다(
    postgres_database_url, tmp_path, choice
):
    runtime = _runtime(tmp_path, postgres_database_url)
    metadata.create_all(runtime.engine)
    seeded = _seed_report(runtime.engine, create_review=False, storage=runtime.storage)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        report.prepare_job(u, {"target_id": seeded["revision_id"]}, runtime)
        output_ids = [
            row["id"]
            for row in u.rows("report_outputs", revision_id=seeded["revision_id"])
        ]
        review_request, _, _, _ = review.request_review(
            u,
            seeded["owner_id"],
            {
                "expected_revision_id": seeded["revision_id"],
                "output_ids": output_ids,
            },
            {"report_id": seeded["report_id"]},
            {},
            runtime,
        )

    approval_body = {
        "expected_revision_id": seeded["revision_id"],
        "expected_config_digest": digest(seeded["config"]),
    }
    approval_path = {"review_id": review_request["id"]}
    approval_locked = Event()
    save_started = Event()

    def approve_first():
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            participants = review_flow.mutation_users(
                u,
                seeded["reviewer_id"],
                "approveReport",
                approval_body,
                approval_path,
            )
            u.lock_users(*participants)
            approval_locked.set()
            if not save_started.wait(10):
                raise TimeoutError("경합 편집 요청이 시작되지 않았습니다")
            return review_flow.approve(
                u,
                seeded["reviewer_id"],
                approval_body,
                approval_path,
                {},
                runtime,
            )

    def save_against_approval():
        if not approval_locked.wait(10):
            raise TimeoutError("승인 트랜잭션이 사용자 잠금을 획득하지 못했습니다")
        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            u.owner("edit_sessions", seeded["edit_id"], seeded["owner_id"], "user_id")
            save_started.set()
            try:
                report.save_draft(
                    u,
                    seeded["owner_id"],
                    {
                        "expected_revision_id": seeded["revision_id"],
                        "expected_draft_version": 0,
                        "draft": _draft("승인과 겹친 편집 내용", seeded),
                    },
                    {"edit_id": seeded["edit_id"]},
                    {},
                    runtime,
                )
                return "saved"
            except AppError as error:
                return error.info["code"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        approval = pool.submit(approve_first)
        save = pool.submit(save_against_approval)
        approval.result(timeout=20)
        save_result = save.result(timeout=20)

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        before_choice = u.get("edit_sessions", seeded["edit_id"])
        assert before_choice["status"] == "awaiting_choice"
        assert u.one("active_slots", owner_id=seeded["owner_id"]) is None
        chosen = report.choose(
            u,
            seeded["owner_id"],
            {"expected_draft_version": 0, "choice": choice},
            {"edit_id": seeded["edit_id"]},
            {},
            runtime,
        )
        if choice == "continue":
            report.save_draft(
                u,
                seeded["owner_id"],
                {
                    "expected_revision_id": seeded["revision_id"],
                    "expected_draft_version": chosen["draft_version"],
                    "draft": _draft("승인 후 계속 작성한 내용", seeded),
                },
                {"edit_id": seeded["edit_id"]},
                {},
                runtime,
            )
        latest = u.get("edit_sessions", seeded["edit_id"])
        slot = u.one("active_slots", owner_id=seeded["owner_id"])
        run = u.get("workflow_runs", latest["run_id"])

    runtime.engine.dispose()
    assert save_result == "EDIT_CHOICE_REQUIRED"
    if choice == "continue":
        assert run["id"] != seeded["run_id"]
        assert run["status"] == "editing"
        assert latest["status"] == "editing"
        assert latest["draft_version"] == 1
        assert (
            latest["draft_body"]["body"]["sections"][0]["text"]
            == "승인 후 계속 작성한 내용"
        )
        assert slot["run_id"] == latest["run_id"]
    else:
        assert run["id"] == seeded["run_id"]
        assert run["status"] == "approved"
        assert latest["status"] == "cancelled"
        assert latest["draft_body"] is None
        assert slot is None


def test_postgresql_같은_초안버전의_동시저장은_하나만성공한다(postgres_database_url):
    engine = sa.create_engine(postgres_database_url, pool_size=2, max_overflow=0)
    metadata.create_all(engine)
    seeded = _seed_report(engine)
    barrier = Barrier(2)

    def save(text):
        barrier.wait()
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            try:
                report.save_draft(
                    u,
                    seeded["owner_id"],
                    {
                        "expected_revision_id": seeded["revision_id"],
                        "expected_draft_version": 0,
                        "draft": _draft(text, seeded),
                    },
                    {"edit_id": seeded["edit_id"]},
                    {},
                    SimpleNamespace(config=Config(_env_file=None)),
                )
                return "saved"
            except AppError as error:
                return error.info["code"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(save, text) for text in ("동시 저장 A", "동시 저장 B")]
        results = [future.result(timeout=15) for future in futures]

    with engine.begin() as connection:
        latest = UnitOfWork(connection).get("edit_sessions", seeded["edit_id"])
    engine.dispose()
    assert results.count("saved") == 1
    assert results.count("DRAFT_VERSION_CONFLICT") == 1
    assert latest["draft_version"] == 1
    assert latest["draft_body"]["body"]["sections"][0]["text"] in {
        "동시 저장 A",
        "동시 저장 B",
    }
