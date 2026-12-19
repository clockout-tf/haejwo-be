"""임시 보고서 편집·검수 경합의 PostgreSQL 회귀 검증."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from email import policy
from email.parser import BytesParser
from hashlib import sha256
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from httpx import Response

from app.bootstrap import Runtime
from app.core.config import Config
from app.core.contracts import digest
from app.core.exceptions import AppError
from app.main import create_app
from app.modules.auth.service import csrf, issue_session
from app.modules.classification import initialize_policy
from app.modules.report import service as report
from app.modules.review import service as review
from app.modules.settings.service import initialize
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from app.use_cases import (
    report_flow,
    review_flow,
)
from app.use_cases.review_flow import commit_edit
from app.workers.engine import execute
from tests.api_contract_checks import assert_success
from tests.fixtures.pdf_fonts import pdf_font_paths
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
        # 편집·검토 회귀의 가상 보고서는 확인된 L1로 고정한다.
        initialize_policy(u, "report", report_id, "L1", owner_id)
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


def _runtime(tmp_path, database_url):
    regular, bold = pdf_font_paths()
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

        def post(
            role: str, path: str, body: dict, key: str, *, method: str = "POST"
        ) -> Response:
            token = sessions[role]
            client.cookies.set("haejwo_session", token)
            return client.request(
                method,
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


def test_검토_요청_http는_검증된_출력을_고정한다(review_http_case):
    runtime, seeded, outputs, blob, post = review_http_case
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        edit = u.get("edit_sessions", seeded["edit_id"])
        invalid_draft = dict(edit["draft_body"])
        invalid_config = dict(invalid_draft["delivery_config"])
        invalid_recipients = [
            dict(recipient) for recipient in invalid_config["recipients"]
        ]
        invalid_recipients[0]["email"] = "not-an-email"
        invalid_config["recipients"] = invalid_recipients
        invalid_draft["delivery_config"] = invalid_config
        draft_version = edit["draft_version"]
    invalid_recipient = post(
        "owner",
        f"/api/v1/edits/{seeded['edit_id']}/draft",
        {
            "expected_revision_id": seeded["revision_id"],
            "expected_draft_version": draft_version,
            "draft": invalid_draft,
        },
        "review-invalid-recipient",
        method="PUT",
    )
    assert invalid_recipient.status_code == 422
    assert invalid_recipient.json()["error"]["code"] == "VALIDATION_ERROR"
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        unchanged_edit = u.get("edit_sessions", seeded["edit_id"])
        assert unchanged_edit["draft_version"] == draft_version
        assert (
            unchanged_edit["draft_body"]["delivery_config"]["recipients"][0]["email"]
            == "recipient@example.test"
        )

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


def test_전달대상_닉네임은_명시적으로_요청한_작성자에게만_제공한다(review_http_case):
    runtime, seeded, _, _, request = review_http_case
    path = f"/api/v1/reports/{seeded['report_id']}"
    with runtime.engine.begin() as connection:
        store = UnitOfWork(connection)
        reviewer = store.get("users", seeded["reviewer_id"])
        store.change(
            "users", {"id": reviewer["id"]}, nickname="김과장", nickname_key="김과장"
        )
        revision = store.get("report_revisions", seeded["revision_id"])
        config = revision["delivery_config"]
        config["recipients"].append(
            {
                **config["recipients"][0],
                "email": reviewer["email"],
                "address_kind": "cc",
                "recipient_role": "reference",
                "required_recipient": False,
            }
        )
        store.change(
            "report_revisions", {"id": seeded["revision_id"]}, delivery_config=config
        )

    def read(role, suffix=""):
        response = request(role, path + suffix, None, str(uuid4()), method="GET")
        assert response.status_code == 200, response.text
        return response.json()["data"]

    assert "recipient_nicknames" not in read("owner")
    assert read("owner", "?audience=nicknames")["recipient_nicknames"] == [
        {"email": reviewer["email"], "nickname": "김과장"}
    ]
    with runtime.engine.begin() as connection:
        UnitOfWork(connection).change(
            "users", {"id": reviewer["id"]}, nickname=None, nickname_key=None
        )
    assert read("owner", "?audience=nicknames")["recipient_nicknames"] == []
