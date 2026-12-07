import pytest

from app.core.exceptions import AppError
from app.modules.delivery.service import render_send
from app.modules.report import validate_recipients


@pytest.mark.parametrize(
    "email",
    [
        "first@example.test,second@example.test",
        "first@example.test;second@example.test",
        '"Name" <first@example.test>',
        "first @example.test",
        "first@example.test\r\nBcc: second@example.test",
        "first@example.test\x00",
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
