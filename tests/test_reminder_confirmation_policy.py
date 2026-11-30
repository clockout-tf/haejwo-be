from datetime import timedelta
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.core.exceptions import AppError
from app.modules.reminder import service as reminder
from app.modules.settings import service as settings
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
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
        reminder.tick(u)
        assert (
            u.get("confirmation_records", confirmation["id"])["classification"]
            == "excluded"
        )
        assert not u.rows("notification_deliveries", request_id=request["id"])
        u.timestamp = start + timedelta(hours=2)
        reminder.tick(u)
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
        settings.admin_exclude(
            u,
            ids["admin"],
            {"user_id": ids["recipient"], "excluded": True, "reason": "요청"},
            {"org_id": ids["org"]},
            {},
            None,
        )
        reminder.tick(u)
        assert (
            u.get("confirmation_records", confirmation["id"])["classification"]
            == "excluded"
        )
        notices = u.rows("notification_deliveries", request_id=request["id"])
        assert len(notices) == 1 and notices[0]["status"] == "suppressed"
        u.timestamp += timedelta(minutes=1)
        settings.admin_exclude(
            u,
            ids["admin"],
            {"user_id": ids["recipient"], "excluded": False, "reason": "해제"},
            {"org_id": ids["org"]},
            {},
            None,
        )
        reminder.tick(u)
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
        settings.update_absence(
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
