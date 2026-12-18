"""승인 뒤 바뀐 권한·정책·수신자는 전송 전에 전체를 차단한다."""

from app.platform.database.store import UnitOfWork
from app.workers.engine import execute
from tests.test_independent_team_delivery import _prepare_team_report
from tests.test_report_sensitive_delivery import _approve, _request

pytest_plugins = (
    "tests.test_input_readiness",
    "tests.test_report_edit_conflicts",
    "tests.test_company_workflows",
)


def _spy_send(monkeypatch, runtime):
    calls = []
    original_send = runtime.adapters.send

    def send(*args):
        calls.append(args)
        return original_send(*args)

    monkeypatch.setattr(runtime.adapters, "send", send)
    return calls


def _assert_no_partial_send(runtime, approval_id: str, calls: list[tuple]):
    assert calls == []
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        messages = u.rows("delivery_messages", approval_id=approval_id)
        assert messages
        assert all(message["status"] != "accepted" for message in messages)
    assert not list((runtime.config.storage_dir.parent / "mailbox").glob("*.eml"))


def test_승인후_수신파일권한이_철회되면_외부발송을_호출하지_않는다(
    review_http_case, monkeypatch
):
    runtime, seeded, outputs, _, post = review_http_case
    _, _, send_job, _, file_ref_id = _prepare_team_report(
        runtime, seeded, outputs, post
    )
    calls = _spy_send(monkeypatch, runtime)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        grants = u.rows(
            "resource_grants",
            user_id=seeded["reviewer_id"],
            resource_id=file_ref_id,
        )
        assert grants
        for grant in grants:
            u.change("resource_grants", {"id": grant["id"]}, revoked_at=u.timestamp)
        message = u.get("delivery_messages", send_job["target_id"])

    assert not execute(runtime, send_job["id"])
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        failed = u.get("jobs", send_job["id"])
        assert failed["status"] == "failed"
        assert failed["error_code"] == "RESOURCE_NOT_FOUND"
    _assert_no_partial_send(runtime, message["approval_id"], calls)


def test_승인후_기밀등급이_L3로_강화되면_외부발송을_호출하지_않는다(
    review_http_case, monkeypatch
):
    runtime, seeded, outputs, _, post = review_http_case
    summary = _request(runtime, seeded, outputs)
    approved = _approve(post, seeded, summary, "approval-policy-upgrade-l3")
    assert approved.status_code == 201, approved.json()
    approval_id = approved.json()["data"]["id"]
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
            classification="L3",
            confirmation_state="confirmed",
        )
        [message] = u.rows("delivery_messages", approval_id=approval_id)
        [send_job] = u.rows("jobs", kind="send_message", target_id=message["id"])
    calls = _spy_send(monkeypatch, runtime)

    assert not execute(runtime, send_job["id"])
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        failed = u.get("jobs", send_job["id"])
        assert failed["status"] == "failed"
        assert failed["error_code"] == "CLASSIFICATION_DENIED"
    _assert_no_partial_send(runtime, approval_id, calls)


def test_승인후_수신대상이_변경되면_외부발송을_호출하지_않는다(
    review_http_case, monkeypatch
):
    runtime, seeded, outputs, _, post = review_http_case
    summary = _request(runtime, seeded, outputs)
    approved = _approve(post, seeded, summary, "approval-recipient-change")
    assert approved.status_code == 201, approved.json()
    approval_id = approved.json()["data"]["id"]
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        [message] = u.rows("delivery_messages", approval_id=approval_id)
        recipients = u.rows("delivery_recipients", message_id=message["id"])
        assert recipients
        u.change(
            "delivery_recipients",
            {"id": recipients[0]["id"]},
            email="changed-after-approval@example.test",
        )
        [send_job] = u.rows("jobs", kind="send_message", target_id=message["id"])
    calls = _spy_send(monkeypatch, runtime)

    assert not execute(runtime, send_job["id"])
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        failed = u.get("jobs", send_job["id"])
        assert failed["status"] == "failed"
        assert failed["error_code"] == "APPROVAL_OUTPUT_MISMATCH"
    _assert_no_partial_send(runtime, approval_id, calls)
