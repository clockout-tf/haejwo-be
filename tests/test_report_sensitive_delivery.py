"""승인·전달 지점의 민감정보 차단 통합 시험(haejwo-be#243). 값은 모두 가상 값이다.

검사 기능이 생기기 전에 저장된 버전을 흉내 내려고 정식 본문을 DB 에서 직접 바꾼다.
"""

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
