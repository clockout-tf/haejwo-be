"""승인·전달 지점의 민감정보 차단 통합 시험(haejwo-be#243). 값은 모두 가상 값이다.

검사 기능이 생기기 전에 저장된 버전을 흉내 내려고 정식 본문을 DB 에서 직접 바꾼다.
"""

import pytest

from app.core.exceptions import AppError
from app.modules.delivery import service as delivery_service
from app.modules.report import sensitive_guard
from app.platform.database.store import UnitOfWork
from app.use_cases import review_flow
from app.workers.engine import execute
from tests.test_report_edit_conflicts import review_http_case  # noqa: F401

CARD = "4111 1111 1111 1111"
PHONE = "010-1234-5678"


def _plant(runtime, revision_id: str, text: str) -> None:
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        body = u.get("report_revisions", revision_id)["body"]
        body["sections"][0]["text"] = text
        u.change("report_revisions", {"id": revision_id}, body=body)


def _request(runtime, seeded, outputs) -> dict:
    with runtime.engine.begin() as connection:
        return review_flow.request_review(
            UnitOfWork(connection),
            seeded["owner_id"],
            {
                "expected_revision_id": seeded["revision_id"],
                "output_ids": [output["id"] for output in outputs],
            },
            {"report_id": seeded["report_id"]},
            {},
            runtime,
        )


def _approve(post, seeded, summary, key: str):
    return post(
        "reviewer",
        f"/api/v1/review-requests/{summary['id']}/approve",
        {
            "expected_revision_id": seeded["revision_id"],
            "expected_config_digest": summary["config_digest"],
        },
        key,
    )


def test_검사_전_버전에_남은_높은_등급은_승인을_막는다(review_http_case):  # noqa: F811
    runtime, seeded, outputs, _, post = review_http_case
    summary = _request(runtime, seeded, outputs)
    _plant(runtime, seeded["revision_id"], f"결제 카드 {CARD}")

    response = _approve(post, seeded, summary, "approve-sensitive")

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "SENSITIVE_DATA_BLOCKED"
    assert CARD not in str(response.json())
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.rows("approvals", review_request_id=summary["id"]) == []


def test_전달_직전_그_외_등급이면_발송하지_않고_재실행해도_보내지_않는다(
    review_http_case,  # noqa: F811
):
    runtime, seeded, outputs, _, post = review_http_case
    summary = _request(runtime, seeded, outputs)
    _plant(runtime, seeded["revision_id"], f"담당 {PHONE}")
    approved = _approve(post, seeded, summary, "approve-phone")
    assert approved.status_code == 201, approved.json()
    [message_id] = approved.json()["data"]["delivery_message_ids"]
    with runtime.engine.begin() as connection:
        [job] = UnitOfWork(connection).rows(
            "jobs", kind="send_message", target_id=message_id
        )

    assert not execute(runtime, job["id"])
    assert not execute(runtime, job["id"])

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        failed = u.get("jobs", job["id"])
        assert failed["status"] == "failed"
        assert failed["error_code"] == "SENSITIVE_DATA_BLOCKED"
        assert failed["error_info"]["retryable"] is False
        assert u.get("delivery_messages", message_id)["status"] != "accepted"
        assert u.rows("jobs", kind="send_message", target_id=message_id) == [failed]
    mailbox = runtime.config.storage_dir.parent / "mailbox"
    assert not list(mailbox.glob("*.eml"))


def test_탐지_모듈이_실패하면_전달하지_않는다(review_http_case):  # noqa: F811
    runtime, seeded, outputs, _, post = review_http_case
    summary = _request(runtime, seeded, outputs)
    approved = _approve(post, seeded, summary, "approve-detector-down")
    assert approved.status_code == 201, approved.json()
    [message_id] = approved.json()["data"]["delivery_message_ids"]
    with runtime.engine.begin() as connection:
        [job] = UnitOfWork(connection).rows(
            "jobs", kind="send_message", target_id=message_id
        )

    def broken(_blocks):
        raise RuntimeError("detector down")

    # 전체 실행에서 monkeypatch 복원이 되지 않은 일이 있어 직접 되돌린다.
    original = sensitive_guard.scan_blocks
    sensitive_guard.scan_blocks = broken
    try:
        assert not execute(runtime, job["id"])
    finally:
        sensitive_guard.scan_blocks = original

    with runtime.engine.begin() as connection:
        failed = UnitOfWork(connection).get("jobs", job["id"])
        assert failed["error_code"] == "SENSITIVE_CHECK_UNAVAILABLE"
    mailbox = runtime.config.storage_dir.parent / "mailbox"
    assert not list(mailbox.glob("*.eml"))


def test_승인뒤_L2로_변경된_보고서는_외부수신자에게_한통도_보내지_않는다(
    review_http_case,  # noqa: F811
):
    runtime, seeded, outputs, _, post = review_http_case
    summary = _request(runtime, seeded, outputs)
    approved = _approve(post, seeded, summary, "approve-l2-recipient")
    assert approved.status_code == 201, approved.json()
    [message_id] = approved.json()["data"]["delivery_message_ids"]

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        policy = u.one(
            "classification_policies",
            resource_type="report",
            resource_id=seeded["report_id"],
        )
        u.change(
            "classification_policies",
            {"id": policy["id"]},
            classification="L2",
            confirmation_state="confirmed",
        )
        [job] = u.rows("jobs", kind="send_message", target_id=message_id)

    assert not execute(runtime, job["id"])

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        failed = u.get("jobs", job["id"])
        assert failed["status"] == "failed"
        assert failed["error_code"] == "CLASSIFICATION_DENIED"
        assert u.get("delivery_messages", message_id)["status"] != "accepted"
    mailbox = runtime.config.storage_dir.parent / "mailbox"
    assert not list(mailbox.glob("*.eml"))


def test_수신_뒤_보고서가_L2로_변경되면_현재_외부수신자는_열람할_수_없다(
    review_http_case,  # noqa: F811
):
    from uuid import uuid4

    runtime, seeded, outputs, _, post = review_http_case
    recipient_id = str(uuid4())
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.add(
            "users",
            id=recipient_id,
            google_sub=f"delivery-recipient-{recipient_id}",
            email="recipient@example.test",
            display_name="수신자",
            status="active",
            state_version=1,
        )
    summary = _request(runtime, seeded, outputs)
    approved = _approve(post, seeded, summary, "approve-recipient-current-policy")
    assert approved.status_code == 201, approved.json()
    [message_id] = approved.json()["data"]["delivery_message_ids"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        [job] = u.rows("jobs", kind="send_message", target_id=message_id)
    assert execute(runtime, job["id"])

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        recipient = u.one(
            "delivery_recipients",
            message_id=message_id,
            user_id_at_delivery=recipient_id,
        )
        assert recipient is not None
        assert delivery_service.received(u, recipient_id, recipient["id"])
        policy = u.one(
            "classification_policies",
            resource_type="report",
            resource_id=seeded["report_id"],
        )
        u.change(
            "classification_policies",
            {"id": policy["id"]},
            classification="L2",
            confirmation_state="confirmed",
        )
        with pytest.raises(AppError) as error:
            delivery_service.received(u, recipient_id, recipient["id"])
        assert error.value.info["code"] == "RESOURCE_NOT_FOUND"


@pytest.mark.parametrize("change", ["L2", "L3", "revoke"])
def test_수신자_PDF도_다운로드_시점의_보고서_반출정책을_다시_검사한다(
    review_http_case,  # noqa: F811
    change,
):
    from uuid import uuid4

    from fastapi.testclient import TestClient

    from app.main import create_app
    from app.modules.auth.service import issue_session

    runtime, seeded, outputs, _, post = review_http_case
    recipient_id = str(uuid4())
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.add(
            "users",
            id=recipient_id,
            google_sub=f"delivery-file-recipient-{recipient_id}",
            email="recipient@example.test",
            display_name="수신자",
            status="active",
            state_version=1,
        )
        recipient_session = issue_session(u, recipient_id)
    summary = _request(runtime, seeded, outputs)
    approved = _approve(post, seeded, summary, "approve-recipient-file-policy")
    assert approved.status_code == 201, approved.json()
    [message_id] = approved.json()["data"]["delivery_message_ids"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        [job] = u.rows("jobs", kind="send_message", target_id=message_id)
    assert execute(runtime, job["id"])

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        file_ref_id = u.one(
            "approval_files",
            approval_id=approved.json()["data"]["id"],
            audience_key=u.get("delivery_messages", message_id)["audience_key"],
            role="pdf",
        )["file_ref_id"]
        policy = u.one(
            "classification_policies",
            resource_type="report",
            resource_id=seeded["report_id"],
        )
        grant = u.one(
            "resource_grants",
            resource_kind="file_ref",
            resource_id=file_ref_id,
            user_id=recipient_id,
        )
        assert grant is not None
        delivery_row = u.one(
            "delivery_recipients",
            message_id=message_id,
            user_id_at_delivery=recipient_id,
        )
        assert delivery_service.received(u, recipient_id, delivery_row["id"])
        assert u.one(
            "delivery_recipients",
            message_id=message_id,
            user_id_at_delivery=recipient_id,
        )
        assert u.rows(
            "resource_grants",
            resource_kind="file_ref",
            resource_id=file_ref_id,
            user_id=recipient_id,
        )

    api = create_app(runtime.config)
    api.state.runtime = runtime
    with TestClient(api, raise_server_exceptions=False) as client:
        client.cookies.set("haejwo_session", recipient_session)
        initial = client.get(f"/api/v1/files/{file_ref_id}")
        assert initial.status_code == 200
        assert initial.content.startswith(b"%PDF-")

        with runtime.engine.begin() as connection:
            u = UnitOfWork(connection)
            if change == "revoke":
                u.change(
                    "resource_grants",
                    {"id": grant["id"]},
                    revoked_at=u.timestamp,
                    access_state="inaccessible",
                )
            else:
                u.change(
                    "classification_policies",
                    {"id": policy["id"]},
                    classification=change,
                    confirmation_state="confirmed",
                )

        blocked = client.get(f"/api/v1/files/{file_ref_id}")
        if change == "revoke":
            assert blocked.status_code == 404
            assert blocked.json()["error"]["code"] == "RESOURCE_NOT_FOUND"
        else:
            assert blocked.status_code == 403
            assert blocked.json()["error"]["code"] == "CLASSIFICATION_DENIED"


def test_발송시작_뒤_분류가_바뀌면_최종정책대조가_메일어댑터를_막는다(
    review_http_case,  # noqa: F811
    monkeypatch,
):
    runtime, seeded, outputs, _, post = review_http_case
    summary = _request(runtime, seeded, outputs)
    approved = _approve(post, seeded, summary, "approve-final-policy-recheck")
    assert approved.status_code == 201, approved.json()
    [message_id] = approved.json()["data"]["delivery_message_ids"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        [job] = u.rows("jobs", kind="send_message", target_id=message_id)

    original = delivery_service.authorize_approved_snapshot
    checks = 0

    def change_policy_at_final_gate(u, current_job):
        nonlocal checks
        checks += 1
        if checks == 3:
            policy = u.one(
                "classification_policies",
                resource_type="report",
                resource_id=seeded["report_id"],
            )
            u.change(
                "classification_policies",
                {"id": policy["id"]},
                classification="L2",
                confirmation_state="confirmed",
            )
        return original(u, current_job)

    monkeypatch.setattr(
        delivery_service, "authorize_approved_snapshot", change_policy_at_final_gate
    )
    import app.workers.engine as engine_module

    monkeypatch.setattr(
        engine_module, "authorize_approved_snapshot", change_policy_at_final_gate
    )

    assert not execute(runtime, job["id"])
    assert checks == 3

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        failed = u.get("jobs", job["id"])
        [attempt] = u.rows("job_attempts", job_id=job["id"])
        assert failed["status"] == "failed"
        assert failed["error_code"] == "CLASSIFICATION_DENIED"
        assert attempt["effect_started_at"] is not None
        assert attempt["outcome"] == "failed"
        assert attempt["error_info"]["external_result"] == "not_applicable"
        assert failed["error_info"]["retryable"] is False
        assert u.get("delivery_messages", message_id)["status"] != "accepted"
    mailbox = runtime.config.storage_dir.parent / "mailbox"
    assert not list(mailbox.glob("*.eml"))


def test_승인된_저장_대상이_끊기면_메일도_전송하지_않는다(review_http_case):  # noqa: F811
    from uuid import uuid4

    from app.modules.report import service as report_service
    from app.use_cases.review_flow import commit_edit

    runtime, seeded, outputs, _, post = review_http_case
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        drive = u.add(
            "integrations",
            user_id=seeded["owner_id"],
            provider="google",
            account_ref=f"delivery-output-{uuid4()}",
            granted_scopes=["https://www.googleapis.com/auth/drive.file"],
            encrypted_credentials={"fixture": True},
            status="active",
        )
        source = u.add(
            "sources",
            user_id=seeded["owner_id"],
            kind="drive",
            purpose="output",
            integration_id=drive["id"],
            device_id=None,
            locator="approved-output",
            status="active",
        )
        edit = u.get("edit_sessions", seeded["edit_id"])
        draft = edit["draft_body"]
        draft["delivery_config"]["output_source_ids"] = [source["id"]]
        saved = report_service.save_draft(
            u,
            seeded["owner_id"],
            {
                "expected_revision_id": seeded["revision_id"],
                "expected_draft_version": edit["draft_version"],
                "draft": draft,
            },
            {"edit_id": seeded["edit_id"]},
            {},
            runtime,
        )
        revision = commit_edit(
            u,
            seeded["owner_id"],
            {
                "expected_revision_id": seeded["revision_id"],
                "expected_draft_version": saved["draft_version"],
            },
            {"edit_id": seeded["edit_id"]},
            {},
            runtime,
        )
        output_job = report_service.prepare_outputs(
            u,
            seeded["owner_id"],
            {"expected_revision_id": revision["id"]},
            {"revision_id": revision["id"]},
            {},
            runtime,
        )
    assert execute(runtime, output_job["job_id"])
    with runtime.engine.begin() as connection:
        outputs = UnitOfWork(connection).rows(
            "report_outputs", revision_id=revision["id"]
        )
    current_seed = {**seeded, "revision_id": revision["id"]}

    summary = _request(runtime, current_seed, outputs)
    approved = _approve(post, current_seed, summary, "approve-storage-target")
    assert approved.status_code == 201, approved.json()
    [message_id] = approved.json()["data"]["delivery_message_ids"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        u.change("sources", {"id": source["id"]}, status="disconnected")
        [job] = u.rows("jobs", kind="send_message", target_id=message_id)

    assert not execute(runtime, job["id"])

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        failed = u.get("jobs", job["id"])
        assert failed["status"] == "failed"
        assert failed["error_code"] == "SOURCE_ACCESS_FAILED"
        assert u.get("delivery_messages", message_id)["status"] != "accepted"
    mailbox = runtime.config.storage_dir.parent / "mailbox"
    assert not list(mailbox.glob("*.eml"))


@pytest.mark.parametrize("first_effect", ["send", "store"])
def test_L2_허용된_수신자라도_저장대상이_있으면_모든_외부효과를_막는다(
    review_http_case,  # noqa: F811
    first_effect,
    monkeypatch,
):
    from uuid import uuid4

    from app.modules.report import service as report_service
    from app.use_cases.review_flow import commit_edit

    runtime, seeded, _, _, post = review_http_case
    calls = []
    monkeypatch.setattr(
        runtime.adapters,
        "allocate_backup_id",
        lambda *args: calls.append(("allocate", args)) or "remote-id",
    )
    monkeypatch.setattr(
        runtime.adapters,
        "write_backup_file",
        lambda *args: calls.append(("write", args)) or args[-1],
    )
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        drive = u.add(
            "integrations",
            user_id=seeded["owner_id"],
            provider="google",
            account_ref=f"delivery-output-{uuid4()}",
            granted_scopes=["https://www.googleapis.com/auth/drive.file"],
            encrypted_credentials={"fixture": True},
            status="active",
        )
        source = u.add(
            "sources",
            user_id=seeded["owner_id"],
            kind="drive",
            purpose="output",
            integration_id=drive["id"],
            device_id=None,
            locator="approved-output",
            status="active",
        )
        edit = u.get("edit_sessions", seeded["edit_id"])
        draft = edit["draft_body"]
        draft["delivery_config"]["output_source_ids"] = [source["id"]]
        draft["delivery_config"]["recipients"][0]["email"] = u.get(
            "users", seeded["owner_id"]
        )["email"]
        saved = report_service.save_draft(
            u,
            seeded["owner_id"],
            {
                "expected_revision_id": seeded["revision_id"],
                "expected_draft_version": edit["draft_version"],
                "draft": draft,
            },
            {"edit_id": seeded["edit_id"]},
            {},
            runtime,
        )
        revision = commit_edit(
            u,
            seeded["owner_id"],
            {
                "expected_revision_id": seeded["revision_id"],
                "expected_draft_version": saved["draft_version"],
            },
            {"edit_id": seeded["edit_id"]},
            {},
            runtime,
        )
        output_job = report_service.prepare_outputs(
            u,
            seeded["owner_id"],
            {"expected_revision_id": revision["id"]},
            {"revision_id": revision["id"]},
            {},
            runtime,
        )
    assert execute(runtime, output_job["job_id"])
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        outputs = u.rows("report_outputs", revision_id=revision["id"])
    current_seed = {**seeded, "revision_id": revision["id"]}
    summary = _request(runtime, current_seed, outputs)
    approved = _approve(post, current_seed, summary, f"approve-l2-store-{first_effect}")
    assert approved.status_code == 201, approved.json()
    [message_id] = approved.json()["data"]["delivery_message_ids"]

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        policy = u.one(
            "classification_policies",
            resource_type="report",
            resource_id=revision["report_id"],
        )
        u.change(
            "classification_policies",
            {"id": policy["id"]},
            classification="L2",
            confirmation_state="confirmed",
        )
        [send_job] = u.rows("jobs", kind="send_message", target_id=message_id)
        [storage_task] = u.rows(
            "storage_tasks", approval_id=approved.json()["data"]["id"]
        )
        [store_job] = u.rows("jobs", kind="store_backup", target_id=storage_task["id"])

    ordered_jobs = (
        (send_job, store_job) if first_effect == "send" else (store_job, send_job)
    )
    for job in ordered_jobs:
        assert not execute(runtime, job["id"])

    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        assert u.get("jobs", send_job["id"])["error_code"] == "CLASSIFICATION_DENIED"
        assert u.get("jobs", store_job["id"])["error_code"] == "CLASSIFICATION_DENIED"
        assert u.rows("storage_items", storage_task_id=storage_task["id"]) == []
        assert u.rows("backup_packages", revision_id=revision["id"]) == []
    assert calls == []
    assert not list((runtime.config.storage_dir.parent / "mailbox").glob("*.eml"))
