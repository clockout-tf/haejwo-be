from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.core.exceptions import AppError
from app.modules.reminder import service as reminder
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork, run_db_transaction
from app.use_cases import settings_flow
from app.use_cases.reminder_flow import tick as reminder_tick
from scripts.seed import seed


@pytest.fixture
def case(postgres_database_url):
    engine = sa.create_engine(postgres_database_url, hide_parameters=True)
    metadata.create_all(engine)
    ids = seed(engine)
    yield engine, ids
    engine.dispose()


def request_for(u, user, deadline=None):
    request = reminder.create_request(u, user, None, "receipt", str(uuid4()), deadline)
    confirmation = u.one("confirmation_records", request_id=request["id"], user_id=user)
    return request, confirmation


def view(u, user, request):
    reminder.get_request(
        u, user, {}, {"request_id": request["id"]}, {"_verified_view": True}, None
    )


def test_확인_기회가_없으면_기한이_지나도_미확인으로_분류하지_않는다(case):
    engine, ids = case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        request, confirmation = request_for(
            u, ids["recipient"], u.timestamp + timedelta(hours=1)
        )
        u.timestamp += timedelta(hours=2)
        reminder.refresh_confirmations(u, ids["recipient"])
        current = u.get("confirmation_records", confirmation["id"])
        assert current["classification"] == "unavailable"
        assert current["opportunity_at"] is None
        assert u.get("requests", request["id"])["status"] == "open"


def test_확인_기회가_있고_기한이_지나면_미확인으로_분류한다(case):
    engine, ids = case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        request, confirmation = request_for(
            u, ids["recipient"], u.timestamp + timedelta(hours=1)
        )
        view(u, ids["recipient"], request)
        u.timestamp += timedelta(hours=1)
        reminder.refresh_confirmations(u, ids["recipient"])
        assert (
            u.get("confirmation_records", confirmation["id"])["classification"]
            == "unconfirmed"
        )


def test_부재_종료시_다음_알림을_기다리지_않고_새_확인_기회를_안내한다(case):
    engine, ids = case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        start = u.timestamp
        request, confirmation = request_for(
            u, ids["recipient"], start + timedelta(hours=8)
        )
        view(u, ids["recipient"], request)
        u.add(
            "absence_periods",
            user_id=ids["recipient"],
            changed_by=ids["recipient"],
            start_at=start + timedelta(minutes=1),
            end_at=start + timedelta(hours=2),
            timezone="UTC",
            absence_type="half_day",
        )
        u.change(
            "requests", {"id": request["id"]}, next_notify_at=start + timedelta(hours=5)
        )
        u.timestamp = start + timedelta(hours=1)
        reminder_tick(u)
        assert (
            u.get("confirmation_records", confirmation["id"])["classification"]
            == "excluded"
        )
        assert not u.rows("notification_deliveries", request_id=request["id"])
        u.timestamp = start + timedelta(hours=2)
        reminder_tick(u)
        current = u.get("confirmation_records", confirmation["id"])
        assert current["classification"] == "unavailable"
        assert current["opportunity_at"] is None
        assert (
            len(
                u.rows(
                    "notification_deliveries", request_id=request["id"], channel="web"
                )
            )
            == 1
        )
        assert u.get("requests", request["id"])["deadline_at"] == start + timedelta(
            hours=8
        )


def test_확인_기회가_없던_사용자도_부재가_끝나면_즉시_새_알림을_받는다(case):
    engine, ids = case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        start = u.timestamp
        request, confirmation = request_for(
            u, ids["recipient"], start + timedelta(hours=8)
        )
        settings_flow.create_absence(
            u,
            ids["recipient"],
            {
                "start_at": (start + timedelta(minutes=1)).isoformat(),
                "end_at": (start + timedelta(hours=2)).isoformat(),
                "timezone": "UTC",
                "absence_type": "half_day",
            },
            {},
            {},
            None,
        )
        u.change(
            "requests", {"id": request["id"]}, next_notify_at=start + timedelta(hours=5)
        )
        u.timestamp = start + timedelta(hours=1)
        reminder_tick(u)
        assert (
            u.get("confirmation_records", confirmation["id"])["classification"]
            == "excluded"
        )
        assert not u.rows("notification_deliveries", request_id=request["id"])

        u.timestamp = start + timedelta(hours=2)
        reminder_tick(u)

        current = u.get("confirmation_records", confirmation["id"])
        assert current["classification"] == "unavailable"
        assert current["opportunity_at"] is None
        deliveries = u.rows(
            "notification_deliveries",
            request_id=request["id"],
            channel="web",
            status="pending",
        )
        assert len(deliveries) == 1
        assert deliveries[0]["planned_at"] == u.timestamp


@pytest.mark.parametrize(
    "absence_type", ["vacation", "annual_leave", "monthly_leave", "half_day"]
)
def test_부재_유형과_겹치는_구간은_복귀까지_알림을_막고_복귀_후_새_기회를_준다(
    case, absence_type
):
    engine, ids = case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        start = u.timestamp
        request, confirmation = request_for(
            u, ids["recipient"], start + timedelta(hours=8)
        )
        settings_flow.create_absence(
            u,
            ids["recipient"],
            {
                "start_at": (start + timedelta(minutes=30)).isoformat(),
                "end_at": (start + timedelta(hours=1, minutes=30)).isoformat(),
                "timezone": "UTC",
                "absence_type": absence_type,
            },
            {},
            {},
            None,
        )
        settings_flow.create_absence(
            u,
            ids["recipient"],
            {
                "start_at": (start + timedelta(hours=1, minutes=15)).isoformat(),
                "end_at": (start + timedelta(hours=2)).isoformat(),
                "timezone": "UTC",
                "absence_type": absence_type,
            },
            {},
            {},
            None,
        )
        u.change("requests", {"id": request["id"]}, next_notify_at=start)

        u.timestamp = start + timedelta(minutes=30)
        reminder_tick(u)
        assert not u.rows("notification_deliveries", request_id=request["id"])
        assert (
            u.get("confirmation_records", confirmation["id"])["classification"]
            == "excluded"
        )

        u.timestamp = start + timedelta(hours=1, minutes=45)
        reminder_tick(u)

        assert not u.rows("notification_deliveries", request_id=request["id"])
        assert (
            u.get("confirmation_records", confirmation["id"])["classification"]
            == "excluded"
        )
        assert u.get("requests", request["id"])["deadline_at"] == start + timedelta(
            hours=8
        )

        u.timestamp = start + timedelta(hours=2)
        reminder_tick(u)

        deliveries = u.rows(
            "notification_deliveries",
            request_id=request["id"],
            channel="web",
            status="pending",
        )
        assert len(deliveries) == 1
        assert deliveries[0]["planned_at"] == u.timestamp
        u.timestamp += timedelta(seconds=1)
        reminder_tick(u)
        assert (
            len(
                u.rows(
                    "notification_deliveries",
                    request_id=request["id"],
                    channel="web",
                    status="pending",
                )
            )
            == 1
        )


def test_DST_반복_시각의_연차는_UTC_구간_종료까지_알림을_막는다(case):
    engine, ids = case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        start = datetime(2026, 11, 1, 5, 0, tzinfo=UTC)
        u.timestamp = start
        request, confirmation = request_for(u, ids["recipient"])
        settings_flow.create_absence(
            u,
            ids["recipient"],
            {
                "start_at": "2026-11-01T01:30:00-04:00",
                "end_at": "2026-11-01T01:30:00-05:00",
                "timezone": "America/New_York",
                "absence_type": "annual_leave",
            },
            {},
            {},
            None,
        )
        absence = u.rows("absence_periods", user_id=ids["recipient"])[0]
        assert absence["end_at"] - absence["start_at"] == timedelta(hours=1)
        u.change("requests", {"id": request["id"]}, next_notify_at=absence["start_at"])

        u.timestamp = absence["start_at"]
        reminder_tick(u)
        current = u.get("confirmation_records", confirmation["id"])
        assert not u.rows("notification_deliveries", request_id=request["id"])
        assert current["classification"] == "excluded"

        u.timestamp = absence["end_at"] - timedelta(seconds=1)
        reminder_tick(u)
        assert not u.rows("notification_deliveries", request_id=request["id"])

        u.timestamp = absence["end_at"]
        reminder_tick(u)
        current = u.one("confirmation_records", request_id=request["id"])
        assert current["classification"] == "unavailable"
        deliveries = u.rows(
            "notification_deliveries",
            request_id=request["id"],
            channel="web",
            status="pending",
        )
        assert len(deliveries) == 1
        assert deliveries[0]["planned_at"] == absence["end_at"]
        u.timestamp += timedelta(seconds=1)
        reminder_tick(u)
        assert (
            len(
                u.rows(
                    "notification_deliveries",
                    request_id=request["id"],
                    channel="web",
                    status="pending",
                )
            )
            == 1
        )


def test_부재가_알림_사이_끝나면_다음_알림_시각을_기다리지_않고_한_번_안내한다(case):
    engine, ids = case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        start = u.timestamp
        request, confirmation = request_for(u, ids["recipient"])
        u.add(
            "notification_deliveries",
            request_id=request["id"],
            channel="web",
            notification_key=f"web:{uuid4()}",
            status="sent",
            planned_at=start,
        )
        u.change(
            "requests", {"id": request["id"]}, next_notify_at=start + timedelta(hours=5)
        )
        u.add(
            "absence_periods",
            user_id=ids["recipient"],
            changed_by=ids["recipient"],
            start_at=start + timedelta(minutes=30),
            end_at=start + timedelta(hours=2),
            timezone="UTC",
            absence_type="half_day",
        )

        # 부재 시작·종료 구간에는 tick이나 설정 변경이 실행되지 않았다.
        u.timestamp = start + timedelta(hours=3)
        reminder_tick(u)

        current = u.get("confirmation_records", confirmation["id"])
        assert current["classification"] == "unavailable"
        assert current["opportunity_at"] is None
        deliveries = u.rows(
            "notification_deliveries", request_id=request["id"], channel="web"
        )
        assert len(deliveries) == 2
        assert max(row["planned_at"] for row in deliveries) == u.timestamp

        u.timestamp += timedelta(minutes=1)
        reminder_tick(u)
        deliveries = u.rows(
            "notification_deliveries", request_id=request["id"], channel="web"
        )
        assert len(deliveries) == 2


def test_요청_생성_전에_끝난_부재는_즉시_재알림_사유가_되지_않는다(case):
    engine, ids = case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        start = u.timestamp
        u.add(
            "absence_periods",
            user_id=ids["recipient"],
            changed_by=ids["recipient"],
            start_at=start - timedelta(hours=3),
            end_at=start - timedelta(hours=1),
            timezone="UTC",
            absence_type="half_day",
        )
        request, _ = request_for(u, ids["recipient"])
        u.change(
            "requests", {"id": request["id"]}, next_notify_at=start + timedelta(hours=5)
        )

        reminder_tick(u)

        assert not u.rows(
            "notification_deliveries", request_id=request["id"], channel="web"
        )


@pytest.mark.parametrize("classification", ["unavailable", "excluded"])
def test_부재_복귀_자동_재알림은_관리자_수동_정정을_유지한다(case, classification):
    engine, ids = case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        start = u.timestamp
        request, confirmation = request_for(u, ids["recipient"])
        reminder.correct(
            u,
            ids["admin"],
            {"classification": classification, "reason": "관리자 확인"},
            {"org_id": ids["org"], "confirmation_id": confirmation["id"]},
            {},
            None,
        )
        u.change(
            "requests", {"id": request["id"]}, next_notify_at=start + timedelta(hours=5)
        )
        u.add(
            "absence_periods",
            user_id=ids["recipient"],
            changed_by=ids["recipient"],
            start_at=start + timedelta(minutes=30),
            end_at=start + timedelta(hours=2),
            timezone="UTC",
            absence_type="half_day",
        )
        u.timestamp = start + timedelta(hours=3)

        reminder_tick(u)

        current = u.get("confirmation_records", confirmation["id"])
        assert current["classification"] == classification
        assert current["exclusion_reason"] == "manual_correction"
        deliveries = u.rows(
            "notification_deliveries",
            request_id=request["id"],
            channel="web",
            status="pending",
        )
        assert len(deliveries) == 1


@pytest.mark.parametrize("classification", ["unavailable", "excluded"])
def test_부재_복귀시_관리자_수동_정정을_유지하며_재알림을_한번_예약한다(
    case, classification
):
    engine, ids = case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        start = u.timestamp
        request, confirmation = request_for(u, ids["recipient"])
        absence = settings_flow.create_absence(
            u,
            ids["recipient"],
            {
                "start_at": (start + timedelta(minutes=30)).isoformat(),
                "end_at": (start + timedelta(hours=2)).isoformat(),
                "timezone": "UTC",
                "absence_type": "half_day",
            },
            {},
            {},
            None,
        )
        reminder.correct(
            u,
            ids["admin"],
            {"classification": classification, "reason": "관리자 확인"},
            {"org_id": ids["org"], "confirmation_id": confirmation["id"]},
            {},
            None,
        )

        u.timestamp = start + timedelta(hours=1)
        reminder_tick(u)
        current = u.get("confirmation_records", confirmation["id"])
        assert current["classification"] == classification
        assert current["exclusion_reason"] == "manual_correction"
        assert not u.rows(
            "notification_deliveries", request_id=request["id"], channel="web"
        )

        u.timestamp = start + timedelta(hours=3)
        settings_flow.update_absence(
            u,
            ids["admin"],
            {
                "start_at": (start + timedelta(minutes=30)).isoformat(),
                "end_at": (start + timedelta(hours=2)).isoformat(),
                "timezone": "UTC",
                "absence_type": "half_day",
            },
            {
                "org_id": ids["org"],
                "user_id": ids["recipient"],
                "absence_id": absence["id"],
            },
            {},
            None,
        )

        current = u.get("confirmation_records", confirmation["id"])
        assert current["classification"] == classification
        assert current["exclusion_reason"] == "manual_correction"
        assert u.get("requests", request["id"])["next_notify_at"] <= u.timestamp

        reminder_tick(u)
        deliveries = u.rows(
            "notification_deliveries",
            request_id=request["id"],
            channel="web",
            status="pending",
        )
        assert len(deliveries) == 1
        assert deliveries[0]["planned_at"] == u.timestamp

        u.timestamp += timedelta(minutes=1)
        reminder_tick(u)
        assert (
            len(
                u.rows(
                    "notification_deliveries",
                    request_id=request["id"],
                    channel="web",
                    status="pending",
                )
            )
            == 1
        )


def test_부재_복귀_자동_재알림보다_전체_알림_제외가_우선한다(case):
    engine, ids = case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        start = u.timestamp
        request, confirmation = request_for(u, ids["recipient"])
        u.add(
            "absence_periods",
            user_id=ids["recipient"],
            changed_by=ids["recipient"],
            start_at=start + timedelta(minutes=30),
            end_at=start + timedelta(hours=2),
            timezone="UTC",
            absence_type="half_day",
        )
        settings_flow.admin_exclude(
            u,
            ids["admin"],
            {"user_id": ids["recipient"], "excluded": True, "reason": "알림 제외"},
            {"org_id": ids["org"]},
            {},
            None,
        )
        u.change(
            "requests", {"id": request["id"]}, next_notify_at=start + timedelta(hours=5)
        )
        u.timestamp = start + timedelta(hours=3)

        reminder_tick(u)

        current = u.get("confirmation_records", confirmation["id"])
        assert current["classification"] == "excluded"
        assert current["exclusion_reason"] == "alert_policy"
        assert not u.rows(
            "notification_deliveries", request_id=request["id"], channel="web"
        )


def test_일반_확인은_실제_업무_요청을_완료하지_않는다(case):
    engine, ids = case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        request, confirmation = request_for(u, ids["recipient"])
        reminder.acknowledge(
            u, ids["recipient"], {}, {"request_id": request["id"]}, {}, None
        )
        assert (
            u.get("confirmation_records", confirmation["id"])["classification"]
            == "confirmed"
        )
        assert u.get("requests", request["id"])["status"] == "open"


def test_팀_관리자만_같은_팀_확인_기록을_정정한다(case):
    engine, ids = case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        request, confirmation = request_for(u, ids["recipient"])
        correction = reminder.correction(
            u,
            ids["recipient"],
            {"reason": "확인 불가"},
            {"confirmation_id": confirmation["id"]},
            {},
            None,
        )
        body = {"classification": "excluded", "reason": "접근 오류 확인"}
        path = {"org_id": ids["org"], "confirmation_id": confirmation["id"]}
        with pytest.raises(AppError) as forbidden:
            reminder.correct(u, ids["author"], body, path, {}, None)
        assert forbidden.value.status == 404
        reminder.correct(u, ids["admin"], body, path, {}, None)
        row = u.get("confirmation_records", confirmation["id"])
        assert row["classification"] == "excluded"
        assert row["corrected_by"] == ids["admin"]
        resolved = u.get("confirmation_corrections", correction["id"])
        assert resolved["status"] == "resolved"
        assert resolved["decided_by"] == ids["admin"]
        assert resolved["decision_reason"] == "접근 오류 확인"
        assert u.get("requests", request["id"])["status"] == "open"
        reminder.refresh_confirmations(u, ids["recipient"])
        assert (
            u.get("confirmation_records", confirmation["id"])["classification"]
            == "excluded"
        )


def test_전체_알림_제외는_예약을_차단하고_해제시_새_확인_기회를_제공한다(case):
    engine, ids = case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        start = u.timestamp
        request, confirmation = request_for(
            u, ids["recipient"], start + timedelta(hours=4)
        )
        view(u, ids["recipient"], request)
        u.add(
            "notification_deliveries",
            request_id=request["id"],
            channel="web",
            notification_key=f"web:{uuid4()}",
            status="pending",
            planned_at=start,
        )
        u.timestamp += timedelta(minutes=1)
        settings_flow.admin_exclude(
            u,
            ids["admin"],
            {"user_id": ids["recipient"], "excluded": True, "reason": "요청"},
            {"org_id": ids["org"]},
            {},
            None,
        )
        reminder_tick(u)
        assert (
            u.get("confirmation_records", confirmation["id"])["classification"]
            == "excluded"
        )
        notices = u.rows("notification_deliveries", request_id=request["id"])
        assert len(notices) == 1 and notices[0]["status"] == "suppressed"
        u.timestamp += timedelta(minutes=1)
        settings_flow.admin_exclude(
            u,
            ids["admin"],
            {"user_id": ids["recipient"], "excluded": False, "reason": "해제"},
            {"org_id": ids["org"]},
            {},
            None,
        )
        reminder_tick(u)
        current = u.get("confirmation_records", confirmation["id"])
        assert current["classification"] == "unavailable"
        assert current["opportunity_at"] is None
        assert (
            len(
                u.rows(
                    "notification_deliveries",
                    request_id=request["id"],
                    status="pending",
                )
            )
            == 1
        )
        view(u, ids["recipient"], request)
        assert (
            u.get("confirmation_records", confirmation["id"])["opportunity_at"]
            == u.timestamp
        )


@pytest.mark.parametrize("classification", ["unavailable", "excluded"])
def test_관리자_확인_정정은_제외_중에도_자동_재분류로_덮어쓰지_않는다(
    case, classification
):
    engine, ids = case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        request, confirmation = request_for(u, ids["recipient"])
        u.add(
            "notification_deliveries",
            request_id=request["id"],
            channel="web",
            notification_key=f"web:{uuid4()}",
            status="pending",
            planned_at=u.timestamp,
        )
        settings_flow.admin_exclude(
            u,
            ids["admin"],
            {"user_id": ids["recipient"], "excluded": True, "reason": "알림 제외"},
            {"org_id": ids["org"]},
            {},
            None,
        )
        reminder.correct(
            u,
            ids["admin"],
            {"classification": classification, "reason": "관리자 확인"},
            {"org_id": ids["org"], "confirmation_id": confirmation["id"]},
            {},
            None,
        )

        reminder_tick(u)

        current = u.get("confirmation_records", confirmation["id"])
        assert current["classification"] == classification
        assert current["exclusion_reason"] == "manual_correction"
        assert u.get("requests", request["id"])["status"] == "open"
        notices = u.rows("notification_deliveries", request_id=request["id"])
        assert len(notices) == 1 and notices[0]["status"] == "suppressed"

        settings_flow.admin_exclude(
            u,
            ids["admin"],
            {"user_id": ids["recipient"], "excluded": False, "reason": "해제"},
            {"org_id": ids["org"]},
            {},
            None,
        )
        current = u.get("confirmation_records", confirmation["id"])
        assert current["classification"] == classification
        assert current["exclusion_reason"] == "manual_correction"

        view(u, ids["recipient"], request)
        current = u.get("confirmation_records", confirmation["id"])
        assert current["opportunity_at"] == u.timestamp
        assert current["exclusion_reason"] is None


def test_전체_알림_제외중_명시적_미확인_재정정은_거부한다(case):
    engine, ids = case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        _, confirmation = request_for(u, ids["recipient"])
        settings_flow.admin_exclude(
            u,
            ids["admin"],
            {"user_id": ids["recipient"], "excluded": True, "reason": "알림 제외"},
            {"org_id": ids["org"]},
            {},
            None,
        )
        reminder.correct(
            u,
            ids["admin"],
            {"classification": "unavailable", "reason": "확인 불가"},
            {"org_id": ids["org"], "confirmation_id": confirmation["id"]},
            {},
            None,
        )
        confirmation_id = confirmation["id"]

    with pytest.raises(AppError) as error:
        run_db_transaction(
            engine,
            lambda connection: reminder.correct(
                UnitOfWork(connection),
                ids["admin"],
                {"classification": "unconfirmed", "reason": "재정정"},
                {"org_id": ids["org"], "confirmation_id": confirmation_id},
                {},
                None,
            ),
        )
    assert error.value.info["code"] == "INVALID_STATE"

    with engine.begin() as connection:
        current = UnitOfWork(connection).get("confirmation_records", confirmation_id)
        assert current["classification"] == "unavailable"
        assert current["exclusion_reason"] == "manual_correction"


@pytest.mark.parametrize("classification", ["unavailable", "excluded"])
@pytest.mark.parametrize("transition", ["absence", "exclusion", "both"])
def test_수동_정정된_요청은_부재_복귀와_전체_제외_해제_후_새_기회를_받는다(
    case, classification, transition
):
    engine, ids = case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        start = u.timestamp
        deadline = start + timedelta(hours=8)
        request, confirmation = request_for(u, ids["recipient"], deadline)
        view(u, ids["recipient"], request)
        reminder.correct(
            u,
            ids["admin"],
            {"classification": classification, "reason": "접근 제한 정정"},
            {"org_id": ids["org"], "confirmation_id": confirmation["id"]},
            {},
            None,
        )
        corrected = u.get("confirmation_records", confirmation["id"])
        correction = (
            corrected["corrected_by"],
            corrected["corrected_at"],
            corrected["correction_reason"],
        )
        with_absence = transition in {"absence", "both"}
        with_exclusion = transition in {"exclusion", "both"}
        if with_absence:
            absence = settings_flow.create_absence(
                u,
                ids["recipient"],
                {
                    "start_at": (start + timedelta(minutes=30)).isoformat(),
                    "end_at": (start + timedelta(hours=2)).isoformat(),
                    "timezone": "UTC",
                    "absence_type": "half_day",
                },
                {},
                {},
                None,
            )
        u.change(
            "requests", {"id": request["id"]}, next_notify_at=start + timedelta(hours=5)
        )
        u.add(
            "notification_deliveries",
            request_id=request["id"],
            channel="web",
            notification_key=f"web:{uuid4()}",
            status="pending",
            planned_at=start,
        )

        u.timestamp = start + timedelta(hours=1)
        if with_exclusion:
            settings_flow.admin_exclude(
                u,
                ids["admin"],
                {"user_id": ids["recipient"], "excluded": True, "reason": "알림 제외"},
                {"org_id": ids["org"]},
                {},
                None,
            )
        reminder_tick(u)
        notices = u.rows("notification_deliveries", request_id=request["id"])
        assert len(notices) == 1 and notices[0]["status"] == "suppressed"

        u.timestamp = start + timedelta(hours=3)
        if with_absence:
            settings_flow.update_absence(
                u,
                ids["admin"],
                {
                    "start_at": (start + timedelta(minutes=30)).isoformat(),
                    "end_at": (start + timedelta(hours=2)).isoformat(),
                    "timezone": "UTC",
                    "absence_type": "half_day",
                },
                {
                    "org_id": ids["org"],
                    "user_id": ids["recipient"],
                    "absence_id": absence["id"],
                },
                {},
                None,
            )
        if with_exclusion:
            if with_absence:
                reminder_tick(u)
                assert (
                    len(u.rows("notification_deliveries", request_id=request["id"]))
                    == 1
                )
            settings_flow.admin_exclude(
                u,
                ids["admin"],
                {"user_id": ids["recipient"], "excluded": False, "reason": "해제"},
                {"org_id": ids["org"]},
                {},
                None,
            )
        current = u.get("confirmation_records", confirmation["id"])
        current_request = u.get("requests", request["id"])
        assert current["classification"] == classification
        assert current["exclusion_reason"] == "manual_correction"
        assert (
            current["corrected_by"],
            current["corrected_at"],
            current["correction_reason"],
        ) == correction
        assert current_request["deadline_at"] == deadline
        assert current_request["next_notify_at"] <= u.timestamp

        reminder_tick(u)
        pending = u.rows(
            "notification_deliveries",
            request_id=request["id"],
            channel="web",
            status="pending",
        )
        assert len(pending) == 1
        assert pending[0]["planned_at"] == u.timestamp
        current = u.get("confirmation_records", confirmation["id"])
        assert current["classification"] == classification
        assert current["exclusion_reason"] == "manual_correction"
        assert (
            current["corrected_by"],
            current["corrected_at"],
            current["correction_reason"],
        ) == correction

        u.timestamp += timedelta(minutes=1)
        reminder_tick(u)
        pending = u.rows(
            "notification_deliveries",
            request_id=request["id"],
            channel="web",
            status="pending",
        )
        assert len(pending) == 1

        view(u, ids["recipient"], request)
        current = u.get("confirmation_records", confirmation["id"])
        assert current["classification"] == "unavailable"
        assert current["exclusion_reason"] is None
        assert current["opportunity_at"] == u.timestamp
        assert current["corrected_by"] == correction[0]
        assert current["corrected_at"] == correction[1]
        assert current["correction_reason"] == correction[2]
        assert u.get("requests", request["id"])["deadline_at"] == deadline


def test_같은_시각의_전체_제외_설정과_해제도_수동_정정_재알림을_예약한다(case):
    engine, ids = case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        start = u.timestamp
        u.timestamp += timedelta(minutes=1)
        settings_flow.admin_exclude(
            u,
            ids["admin"],
            {"user_id": ids["recipient"], "excluded": True, "reason": "알림 제외 설정"},
            {"org_id": ids["org"]},
            {},
            None,
        )
        request, confirmation = request_for(
            u, ids["recipient"], start + timedelta(hours=8)
        )
        reminder.correct(
            u,
            ids["admin"],
            {"classification": "excluded", "reason": "수동 정정"},
            {"org_id": ids["org"], "confirmation_id": confirmation["id"]},
            {},
            None,
        )
        u.change(
            "requests", {"id": request["id"]}, next_notify_at=start + timedelta(hours=5)
        )
        settings_flow.admin_exclude(
            u,
            ids["admin"],
            {
                "user_id": ids["recipient"],
                "excluded": False,
                "reason": "알림 제외 해제",
            },
            {"org_id": ids["org"]},
            {},
            None,
        )

        events = u.rows(
            "settings_change_records",
            user_id=ids["recipient"],
            kind="alert_exclusion",
        )
        assert events[0]["created_at"] == events[1]["created_at"]
        assert request["created_at"] == events[0]["created_at"]
        current = u.get("confirmation_records", confirmation["id"])
        assert current["classification"] == "excluded"
        assert current["exclusion_reason"] == "manual_correction"
        assert u.get("requests", request["id"])["next_notify_at"] == u.timestamp

        reminder_tick(u)
        pending = u.rows(
            "notification_deliveries",
            request_id=request["id"],
            channel="web",
            status="pending",
        )
        assert len(pending) == 1
        next_notify_at = u.get("requests", request["id"])["next_notify_at"]

        settings_flow.admin_exclude(
            u,
            ids["admin"],
            {"user_id": ids["recipient"], "excluded": False, "reason": "반복 해제"},
            {"org_id": ids["org"]},
            {},
            None,
        )
        assert u.get("requests", request["id"])["next_notify_at"] == next_notify_at
        reminder_tick(u)
        assert (
            len(
                u.rows(
                    "notification_deliveries",
                    request_id=request["id"],
                    channel="web",
                    status="pending",
                )
            )
            == 1
        )


def test_다른_팀_관리자와_일반_사용자는_타인_확인_기록을_볼_수_없다(case):
    engine, ids = case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        request, confirmation = request_for(u, ids["recipient"])
        with pytest.raises(AppError) as error:
            reminder.get_request(
                u, ids["outsider"], {}, {"request_id": request["id"]}, {}, None
            )
        assert error.value.status == 404
        with pytest.raises(AppError) as error:
            reminder.admin_confirmations(
                u, ids["author"], {}, {"org_id": ids["org"]}, {}, None
            )
        assert error.value.status == 404
        with pytest.raises(AppError) as error:
            reminder.correct(
                u,
                ids["outsider"],
                {"classification": "excluded", "reason": "정정"},
                {"org_id": ids["org"], "confirmation_id": confirmation["id"]},
                {},
                None,
            )
        assert error.value.status == 404
        other_org = u.add("organizations", name="다른 팀")
        u.add(
            "org_memberships",
            org_id=other_org["id"],
            user_id=ids["outsider"],
            is_admin=True,
            active=True,
        )
        with pytest.raises(AppError) as error:
            reminder.correct(
                u,
                ids["outsider"],
                {"classification": "excluded", "reason": "정정"},
                {"org_id": other_org["id"], "confirmation_id": confirmation["id"]},
                {},
                None,
            )
        assert error.value.status == 404


def test_관리자가_부재를_소급_정정하면_확인_분류가_재계산된다(case):
    engine, ids = case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        start = u.timestamp
        request, confirmation = request_for(
            u, ids["recipient"], start + timedelta(hours=1)
        )
        view(u, ids["recipient"], request)
        absence = u.add(
            "absence_periods",
            user_id=ids["recipient"],
            changed_by=ids["recipient"],
            start_at=start + timedelta(minutes=10),
            end_at=start + timedelta(minutes=30),
            timezone="UTC",
            absence_type="half_day",
        )
        u.change("requests", {"id": request["id"]}, status="closed")
        u.timestamp = start + timedelta(hours=4)
        reminder.refresh_confirmations(u, ids["recipient"])
        assert (
            u.get("confirmation_records", confirmation["id"])["classification"]
            == "excluded"
        )
        settings_flow.update_absence(
            u,
            ids["admin"],
            {
                "start_at": (start + timedelta(hours=2)).isoformat(),
                "end_at": (start + timedelta(hours=3)).isoformat(),
                "timezone": "UTC",
                "absence_type": "half_day",
            },
            {
                "org_id": ids["org"],
                "user_id": ids["recipient"],
                "absence_id": absence["id"],
            },
            {},
            None,
        )
        assert (
            u.get("confirmation_records", confirmation["id"])["classification"]
            == "unconfirmed"
        )
        history = u.one(
            "settings_change_records", affected_id=absence["id"], kind="absence_update"
        )
        assert history["changed_by"] == ids["admin"]


@pytest.mark.parametrize("classification", ["confirmed", "unconfirmed"])
def test_관리자도_확인_근거가_없으면_확인이나_미확인으로_정정할_수_없다(
    case, classification
):
    engine, ids = case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        _, confirmation = request_for(u, ids["recipient"])
        with pytest.raises(AppError) as error:
            reminder.correct(
                u,
                ids["admin"],
                {"classification": classification, "reason": "정정"},
                {"org_id": ids["org"], "confirmation_id": confirmation["id"]},
                {},
                None,
            )
        assert error.value.info["code"] == "INVALID_STATE"
        assert (
            u.get("confirmation_records", confirmation["id"])["classification"]
            == "unavailable"
        )


def test_확인_불가_정정은_실제_새_확인_기회가_생길_때까지_유지된다(case):
    engine, ids = case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        start = u.timestamp
        request, confirmation = request_for(
            u, ids["recipient"], start + timedelta(hours=1)
        )
        view(u, ids["recipient"], request)
        u.timestamp = start + timedelta(hours=2)
        reminder.refresh_confirmations(u, ids["recipient"])
        assert (
            u.get("confirmation_records", confirmation["id"])["classification"]
            == "unconfirmed"
        )
        reminder.correct(
            u,
            ids["admin"],
            {"classification": "unavailable", "reason": "접근 실패 확인"},
            {"org_id": ids["org"], "confirmation_id": confirmation["id"]},
            {},
            None,
        )
        reminder.refresh_confirmations(u, ids["recipient"])
        assert (
            u.get("confirmation_records", confirmation["id"])["classification"]
            == "unavailable"
        )
        u.timestamp += timedelta(minutes=1)
        view(u, ids["recipient"], request)
        current = u.get("confirmation_records", confirmation["id"])
        assert current["opportunity_at"] == u.timestamp
        assert current["corrected_by"] == ids["admin"]


def test_관리자_재정정은_기존_확인_기회를_다시_검사하고_근거가_있을_때만_미확인으로_바꾼다(
    case,
):
    engine, ids = case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        start = u.timestamp
        request, confirmation = request_for(
            u, ids["recipient"], start + timedelta(hours=1)
        )
        view(u, ids["recipient"], request)
        u.timestamp = start + timedelta(hours=2)
        reminder.refresh_confirmations(u, ids["recipient"])
        assert (
            u.get("confirmation_records", confirmation["id"])["classification"]
            == "unconfirmed"
        )

        reminder.correct(
            u,
            ids["admin"],
            {"classification": "unavailable", "reason": "새 증거 확인"},
            {"org_id": ids["org"], "confirmation_id": confirmation["id"]},
            {},
            None,
        )
        reminder.refresh_confirmations(u, ids["recipient"])
        assert (
            u.get("confirmation_records", confirmation["id"])["classification"]
            == "unavailable"
        )

        reminder.correct(
            u,
            ids["admin"],
            {"classification": "unconfirmed", "reason": "재검토 완료"},
            {"org_id": ids["org"], "confirmation_id": confirmation["id"]},
            {},
            None,
        )

        current = u.get("confirmation_records", confirmation["id"])
        assert current["classification"] == "unconfirmed"
        assert current["exclusion_reason"] is None
        assert current["correction_reason"] == "재검토 완료"


def test_관리자_재정정도_확인_기회가_없으면_미확인으로_바꿀_수_없다(case):
    engine, ids = case
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        _, confirmation = request_for(u, ids["recipient"])
        path = {"org_id": ids["org"], "confirmation_id": confirmation["id"]}
        reminder.correct(
            u,
            ids["admin"],
            {"classification": "unavailable", "reason": "확인 불가"},
            path,
            {},
            None,
        )

    with pytest.raises(AppError) as error:
        run_db_transaction(
            engine,
            lambda connection: reminder.correct(
                UnitOfWork(connection),
                ids["admin"],
                {"classification": "unconfirmed", "reason": "재정정"},
                path,
                {},
                None,
            ),
        )

    assert error.value.info["code"] == "INVALID_STATE"
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        current = u.get("confirmation_records", confirmation["id"])
        assert current["classification"] == "unavailable"
        assert current["exclusion_reason"] == "manual_correction"
