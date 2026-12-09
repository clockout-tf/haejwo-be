from types import SimpleNamespace

import pytest

from app.core.contracts import digest
from app.core.exceptions import AppError
from app.modules.delivery.service import render_send
from app.modules.report import validate_recipients
from app.modules.review import service as review_service


@pytest.mark.parametrize(
    "email",
    [
        "first@example.test,second@example.test",
        "first@example.test;second@example.test",
        '"Name" <first@example.test>',
        "first @example.test",
        "first@example.test\r\nBcc: second@example.test",
        "first@example.test\x00",
        "first@example.test\n",
        "a" * 65 + "@example.test",
        "a@" + "d" * 64 + ".example",
        "a" * 64 + "@" + ".".join(["d" * 63, "e" * 63, "f" * 62]),
        "first@example.test second@example.test",
    ],
)
def test_수신자_이메일은_단일_주소만_허용한다(email):
    with pytest.raises(AppError) as error:
        validate_recipients([{"email": email}], limit=50)
    assert error.value.info["code"] == "VALIDATION_ERROR"
    assert error.value.status == 422


@pytest.mark.parametrize(
    "email",
    [
        "User+tag@sub-domain.example.test",
        "USER@EXAMPLE.TEST",
        "user-name@example.test",
        "o'hara@example.test",
        "!def!xyz%abc@example.test",
        "a" * 64 + "@example.test",
        "a@" + "d" * 63 + ".example",
        "a" * 64 + "@" + ".".join(["d" * 63, "e" * 63, "f" * 61]),
    ],
)
def test_정상_수신자_이메일을_허용한다(email):
    validate_recipients([{"email": email}], limit=50)


def test_메일_렌더링은_헤더_결합_전에_이메일을_검증한다():
    with pytest.raises(AppError) as error:
        render_send(
            None,
            {
                "sender_email": "sender@example.test",
                "message_id": "message-id",
                "recipients": [
                    {
                        "email": "first@example.test,attacker@example.net",
                        "address_kind": "to",
                    }
                ],
                "files": [],
            },
        )
    assert error.value.info["code"] == "VALIDATION_ERROR"


def test_승인시_저장된_수신자_주소를_다시_검증한다(monkeypatch):
    config = {"recipients": [{"email": "legacy@example.test\n"}]}
    revision = {
        "id": "revision-id",
        "owner_id": "owner-id",
        "run_id": "run-id",
        "delivery_config": config,
    }
    review_request = {"status": "pending", "config_digest": digest(config)}
    report = {"latest_revision_id": revision["id"]}
    monkeypatch.setattr(
        review_service,
        "review_access",
        lambda *_args, **_kwargs: (review_request, revision, report),
    )
    monkeypatch.setattr(review_service, "dirty", lambda *_args: False)
    monkeypatch.setattr(review_service, "active_slot_for_run", lambda *_args: True)
    monkeypatch.setattr(
        review_service, "run_by_id", lambda *_args: {"status": "review_pending"}
    )

    with pytest.raises(AppError) as error:
        review_service.approval_context(
            None,
            "reviewer-id",
            {
                "expected_revision_id": revision["id"],
                "expected_config_digest": digest(config),
            },
            {"review_id": "review-id"},
            SimpleNamespace(config=SimpleNamespace(max_report_recipients=50)),
            lock=False,
        )
    assert error.value.info["code"] == "VALIDATION_ERROR"
