from datetime import UTC, datetime, timedelta

from app.modules.reminder.service import _is_channel_notification_throttled

NOW = datetime(2026, 12, 2, tzinfo=UTC)


def delivery(status: str, planned_at: datetime) -> dict:
    return {"status": status, "planned_at": planned_at}


def test_전송_중인_알림은_오래되었어도_새_예약을_막는다():
    deliveries = [delivery("sending", NOW - timedelta(days=1))]

    assert _is_channel_notification_throttled(deliveries, NOW)


def test_최근_한_시간에_열두_건이면_새_예약을_막는다():
    deliveries = [
        delivery("sent", NOW - timedelta(minutes=10 + index)) for index in range(12)
    ]

    assert _is_channel_notification_throttled(deliveries, NOW)


def test_최근_다섯_분_안의_알림은_새_예약을_막는다():
    deliveries = [delivery("sent", NOW - timedelta(minutes=4))]

    assert _is_channel_notification_throttled(deliveries, NOW)


def test_제한_경계에_있는_열한_건은_새_예약을_허용한다():
    deliveries = [
        delivery("sent", NOW - timedelta(minutes=5)),
        *(delivery("sent", NOW - timedelta(minutes=10 + index)) for index in range(10)),
    ]

    assert not _is_channel_notification_throttled(deliveries, NOW)
