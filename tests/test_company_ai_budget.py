"""회사 AI 예산 예약·정산의 동시성과 귀속을 검증한다."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.core.config import CompanyAIBudget, Config
from app.core.exceptions import AppError
from app.modules.auth.companies import create as create_company
from app.modules.workflow.ai_usage import (
    failed_usage,
    record_usage,
    request_started,
    reserve,
)
from app.modules.workflow.jobs import claim_job
from app.modules.workflow.service import register_job
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork

INPUT_ESTIMATE = 100
OUTPUT_LIMIT = 100
REQUEST_COST = 2_000
PRICING = {
    "model": "test-model",
    "input_price": 10_000_000,
    "output_price": 10_000_000,
    "estimate_basis": "test",
}


def _set_company_budget(config, company_id, daily_limit, monthly_limit):
    config.ai_company_budgets[company_id] = CompanyAIBudget(
        daily_limit_microusd=daily_limit,
        monthly_limit_microusd=monthly_limit,
    )


@pytest.fixture
def company_budget_case(postgres_database_url):
    engine = sa.create_engine(postgres_database_url)
    metadata.create_all(engine)
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        actors = [
            u.add(
                "users",
                google_sub=f"issue260-ai-{uuid4()}",
                email=f"issue260-{uuid4()}@example.test",
                display_name=f"actor-{index}",
                status="active",
                state_version=0,
            )["id"]
            for index in range(3)
        ]
        first_company = create_company(u, "예산 회사 1", actors[0], quota_bytes=1_024)
        second_company = create_company(u, "예산 회사 2", actors[2], quota_bytes=1_024)
        u.add(
            "company_memberships",
            company_id=first_company["id"],
            user_id=actors[1],
            active=True,
            is_admin=False,
            revision=1,
        )
        teams = {}
        for index, actor_id in enumerate(actors[:2]):
            team = u.add(
                "organizations",
                company_id=first_company["id"],
                name=f"예산 팀 {index}",
                revision=1,
            )
            u.add(
                "org_memberships",
                org_id=team["id"],
                user_id=actor_id,
                is_admin=False,
                active=True,
            )
            teams[actor_id] = team["id"]
    config = Config(
        _env_file=None,
        app_env="test",
        use_test_adapters=True,
        database_url=postgres_database_url,
        document_index_backend="memory",
        session_secret="issue260-budget-test-only",
        cookie_secure=False,
        ai_daily_cost_limit_microusd=REQUEST_COST,
        ai_monthly_cost_limit_microusd=REQUEST_COST,
        ai_company_budgets={
            first_company["id"]: {
                "daily_limit_microusd": REQUEST_COST,
                "monthly_limit_microusd": REQUEST_COST,
            },
            second_company["id"]: {
                "daily_limit_microusd": REQUEST_COST,
                "monthly_limit_microusd": REQUEST_COST,
            },
        },
    )
    try:
        yield (
            engine,
            config,
            actors,
            first_company["id"],
            second_company["id"],
            teams,
        )
    finally:
        engine.dispose()


def _new_job(engine, company_id, actor_id, *, company_owned=True):
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        company_owner = company_id if company_owned else None
        user_owner = None if company_owned else actor_id
        job = u.add(
            "jobs",
            owner_id=user_owner,
            owner_company_id=company_owner,
            actor_user_id=actor_id if company_owned else None,
            kind="generate_report",
            target_id=str(uuid4()),
            effect_key=f"issue260:{uuid4()}",
            status="running",
            attempt_count=1,
            recovery_round=0,
            lease_epoch=1,
            lease_owner="issue260-worker",
            lease_until=u.timestamp + timedelta(minutes=3),
            input_ref={},
            reconcile_count=0,
        )
        attempt = u.add(
            "job_attempts",
            job_id=job["id"],
            recovery_round=0,
            attempt_no=1,
            lease_epoch=1,
            started_at=u.timestamp,
            usage_user_id=user_owner,
            usage_company_id=company_owner,
            usage_actor_user_id=actor_id if company_owned else None,
            usage_state="not_started",
        )
        return {
            "id": job["id"],
            "lease_epoch": 1,
            "attempt_id": attempt["id"],
            "owner_company_id": company_owner,
        }


def _new_company_team_job(engine, company_id, actor_id, team_id):
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        context = {"kind": "team", "org_id": team_id}
        workflow = u.add(
            "workflows",
            owner_id=None,
            owner_kind="company",
            owner_company_id=company_id,
            assignee_user_id=actor_id,
            created_by=actor_id,
            start_key=f"issue260:{uuid4()}",
            work_context=context,
        )
        run = u.add(
            "workflow_runs",
            workflow_id=workflow["id"],
            owner_id=None,
            owner_kind="company",
            owner_company_id=company_id,
            assignee_user_id=actor_id,
            assignment_epoch=1,
            kind="manual",
            status="running",
            settings_snapshot={},
            period_start=u.timestamp,
            period_end=u.timestamp + timedelta(days=1),
            state_version=1,
            work_context=context,
        )
        job = register_job(
            u,
            "generate_report",
            str(uuid4()),
            actor_id,
            workflow_id=workflow["id"],
            run_id=run["id"],
        )
        claimed = claim_job(u, job["id"], "issue260-worker", ai_adapter_selected=True)
        assert claimed is not None
        return claimed


def _finish_job(engine, job):
    with engine.begin() as connection:
        UnitOfWork(connection).change(
            "jobs",
            {"id": job["id"]},
            status="succeeded",
            lease_owner=None,
            lease_until=None,
        )


def _add_usage(engine, company_id, actor_id, *, state, cost, started_at=None):
    job = _new_job(engine, company_id, actor_id)
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        attempt = u.get("job_attempts", job["attempt_id"])
        values = {
            "usage_state": state,
            "started_at": started_at or u.timestamp,
            "input_token_estimate": INPUT_ESTIMATE,
            "output_token_limit": OUTPUT_LIMIT,
            "reserved_cost_microusd": cost,
            "pricing_snapshot": PRICING,
        }
        if state == "confirmed":
            values.update(
                actual_input_tokens=1,
                actual_output_tokens=1,
                actual_cost_microusd=cost,
            )
        elif state == "unknown":
            values["effect_started_at"] = u.timestamp
        u.change("job_attempts", {"id": attempt["id"]}, **values)
        u.change(
            "jobs",
            {"id": job["id"]},
            status="succeeded",
            lease_owner=None,
            lease_until=None,
        )


def _reserve(engine, job, config, *, timestamp=None):
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        if timestamp is not None:
            u.timestamp = timestamp
        reserve(u, job, INPUT_ESTIMATE, OUTPUT_LIMIT, PRICING, config)


def _attempt(engine, job):
    with engine.begin() as connection:
        return UnitOfWork(connection).get("job_attempts", job["attempt_id"])


def _retry_company_job(engine, job, actor_id):
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        next_epoch = job["lease_epoch"] + 1
        u.change(
            "jobs",
            {"id": job["id"]},
            lease_epoch=next_epoch,
            attempt_count=2,
        )
        attempt = u.add(
            "job_attempts",
            job_id=job["id"],
            recovery_round=0,
            attempt_no=2,
            lease_epoch=next_epoch,
            started_at=u.timestamp,
            usage_user_id=None,
            usage_company_id=job["owner_company_id"],
            usage_actor_user_id=actor_id,
            usage_state="not_started",
        )
        return {**job, "lease_epoch": next_epoch, "attempt_id": attempt["id"]}


def test_같은_회사의_다른_구성원_예약액을_합산하고_회사는_서로_격리한다(
    company_budget_case,
):
    engine, config, actors, first_company, second_company, teams = company_budget_case
    _add_usage(engine, first_company, actors[0], state="reserved", cost=500)
    _add_usage(engine, second_company, actors[2], state="confirmed", cost=500)
    config.ai_daily_cost_limit_microusd = 1
    config.ai_monthly_cost_limit_microusd = 1
    _set_company_budget(config, first_company, REQUEST_COST + 500, REQUEST_COST + 500)
    _set_company_budget(
        config, second_company, REQUEST_COST + 1_000, REQUEST_COST + 1_000
    )

    first_request = _new_company_team_job(
        engine, first_company, actors[1], teams[actors[1]]
    )
    _reserve(engine, first_request, config)
    first_attempt = _attempt(engine, first_request)
    assert first_request["owner_company_id"] == first_company
    assert first_request["actor_user_id"] == actors[1]
    assert first_attempt["usage_company_id"] == first_company
    assert first_attempt["usage_user_id"] is None
    assert first_attempt["usage_actor_user_id"] == actors[1]
    _finish_job(engine, first_request)
    second_request = _new_company_team_job(
        engine, first_company, actors[0], teams[actors[0]]
    )
    with pytest.raises(AppError) as error:
        _reserve(engine, second_request, config)

    assert error.value.info["code"] == "COMPANY_AI_BUDGET_EXCEEDED"
    assert _attempt(engine, second_request)["usage_state"] == "not_started"
    other_company_request = _new_job(engine, second_company, actors[2])
    _reserve(engine, other_company_request, config)
    assert _attempt(engine, other_company_request)["usage_state"] == "reserved"


def test_개인_작업은_회사_한도를_사용하지_않는다(company_budget_case):
    engine, config, actors, company_id, _, _ = company_budget_case
    _set_company_budget(config, company_id, 1, 1)
    personal_request = _new_job(engine, company_id, actors[0], company_owned=False)

    _reserve(engine, personal_request, config)

    assert _attempt(engine, personal_request)["usage_state"] == "reserved"
    assert _attempt(engine, personal_request)["usage_company_id"] is None
    assert _attempt(engine, personal_request)["usage_user_id"] == actors[0]


@pytest.mark.parametrize(
    "missing_field",
    [
        "daily_limit_microusd",
        "monthly_limit_microusd",
        "company_entry",
    ],
)
def test_회사_예산_설정이_하나라도_없으면_예약하지_않는다(
    company_budget_case, missing_field
):
    engine, config, actors, company_id, _, _ = company_budget_case
    if missing_field == "company_entry":
        config.ai_company_budgets.pop(company_id)
    else:
        _set_company_budget(
            config,
            company_id,
            None if missing_field == "daily_limit_microusd" else REQUEST_COST,
            None if missing_field == "monthly_limit_microusd" else REQUEST_COST,
        )
    job = _new_job(engine, company_id, actors[0])

    with pytest.raises(AppError) as error:
        _reserve(engine, job, config)

    assert error.value.info["code"] == "COMPANY_AI_BUDGET_CONFIG_UNAVAILABLE"
    assert error.value.status == 503
    assert error.value.info["message"] == "회사 AI 예산 한도를 확인할 수 없습니다."
    assert error.value.info["resolution_owner"] == "operator"
    assert error.value.info["retryable"] is False
    assert error.value.auto_retry is False
    assert _attempt(engine, job)["usage_state"] == "not_started"


@pytest.mark.parametrize(
    ("daily_limit", "monthly_limit"),
    [(REQUEST_COST - 1, REQUEST_COST), (REQUEST_COST, REQUEST_COST - 1)],
)
def test_일간과_월간_한도를_각각_초과하면_예약하지_않는다(
    company_budget_case, daily_limit, monthly_limit
):
    engine, config, actors, company_id, _, _ = company_budget_case
    _set_company_budget(config, company_id, daily_limit, monthly_limit)
    job = _new_job(engine, company_id, actors[0])

    with pytest.raises(AppError) as error:
        _reserve(engine, job, config)

    assert error.value.info["code"] == "COMPANY_AI_BUDGET_EXCEEDED"
    assert error.value.status == 409
    assert error.value.info["resolution_owner"] == "operator"
    assert error.value.info["retryable"] is False
    assert error.value.auto_retry is False
    expected_period = "일간" if daily_limit < REQUEST_COST else "월간"
    assert (
        error.value.info["message"]
        == f"회사 AI {expected_period} 예산 한도를 초과했습니다."
    )
    assert _attempt(engine, job)["usage_state"] == "not_started"


def test_확정된_실제비용만_정산하고_중복응답은_재청구하지_않는다(company_budget_case):
    engine, config, actors, company_id, _, _ = company_budget_case
    _set_company_budget(config, company_id, REQUEST_COST + 100, REQUEST_COST + 100)
    first = _new_job(engine, company_id, actors[0])
    _reserve(engine, first, config)
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        actual_cost_within_reservation = record_usage(u, first, 10, 0, "test-result")

    assert actual_cost_within_reservation
    assert _attempt(engine, first)["actual_cost_microusd"] == 100
    with engine.begin() as connection:
        duplicate_is_within_reservation = record_usage(
            UnitOfWork(connection), first, 10, 0, "test-result"
        )
    assert duplicate_is_within_reservation
    with pytest.raises(AppError) as duplicate:
        with engine.begin() as connection:
            record_usage(UnitOfWork(connection), first, 10, 0, "duplicate-result")
    assert duplicate.value.info["code"] == "INVALID_STATE"

    second = _new_job(engine, company_id, actors[1])
    _reserve(engine, second, config)
    assert _attempt(engine, second)["usage_state"] == "reserved"


def test_예약보다_큰_확정실비도_한번만_반영하고_잔액부족시_후속호출을_차단한다(
    company_budget_case,
):
    engine, config, actors, company_id, _, _ = company_budget_case
    _set_company_budget(config, company_id, REQUEST_COST * 2, REQUEST_COST * 2)
    completed = _new_job(engine, company_id, actors[0])
    _reserve(engine, completed, config)

    with engine.begin() as connection:
        within_reservation = record_usage(
            UnitOfWork(connection), completed, 300, 0, "over-reservation-result"
        )

    assert not within_reservation
    recorded = _attempt(engine, completed)
    assert recorded["usage_state"] == "confirmed"
    assert recorded["reserved_cost_microusd"] == REQUEST_COST
    assert recorded["actual_cost_microusd"] == REQUEST_COST + 1_000
    with engine.begin() as connection:
        duplicate_is_within_reservation = record_usage(
            UnitOfWork(connection), completed, 300, 0, "over-reservation-result"
        )
    assert not duplicate_is_within_reservation

    next_job = _new_job(engine, company_id, actors[1])
    with pytest.raises(AppError) as error:
        _reserve(engine, next_job, config)

    assert error.value.info["code"] == "COMPANY_AI_BUDGET_EXCEEDED"
    assert _attempt(engine, next_job)["usage_state"] == "not_started"


def test_외부요청전실패는예약을해제하고_결과불명은예약을유지한다(
    company_budget_case,
):
    engine, config, actors, company_id, _, _ = company_budget_case
    first = _new_job(engine, company_id, actors[0])
    _reserve(engine, first, config)
    with engine.begin() as connection:
        failed_usage(UnitOfWork(connection), first["attempt_id"])
    assert _attempt(engine, first)["usage_state"] == "not_started"

    retry = _retry_company_job(engine, first, actors[0])
    _reserve(engine, retry, config)
    assert _attempt(engine, retry)["usage_state"] == "reserved"
    with engine.begin() as connection:
        failed_usage(UnitOfWork(connection), retry["attempt_id"])
    assert _attempt(engine, retry)["usage_state"] == "not_started"

    second = _new_job(engine, company_id, actors[1])
    _reserve(engine, second, config)
    with engine.begin() as connection:
        request_started(UnitOfWork(connection), second)
        failed_usage(UnitOfWork(connection), second["attempt_id"])
    assert _attempt(engine, second)["usage_state"] == "unknown"
    with pytest.raises(AppError) as late_response:
        with engine.begin() as connection:
            record_usage(UnitOfWork(connection), second, 10, 0, "late-result")
    assert late_response.value.info["code"] == "INVALID_STATE"

    third = _new_job(engine, company_id, actors[0])
    with pytest.raises(AppError) as error:
        _reserve(engine, third, config)
    assert error.value.info["code"] == "COMPANY_AI_BUDGET_EXCEEDED"
    assert _attempt(engine, third)["usage_state"] == "not_started"


def test_동시_다른_구성원_예약은_회사_잠금으로_한건만_허용한다(
    company_budget_case,
):
    engine, config, actors, company_id, _, _ = company_budget_case
    barrier = Barrier(2)
    jobs = [
        _new_job(engine, company_id, actors[0]),
        _new_job(engine, company_id, actors[1]),
    ]

    def reserve_concurrently(job):
        with engine.begin() as connection:
            u = UnitOfWork(connection)
            barrier.wait(timeout=5)
            try:
                reserve(u, job, INPUT_ESTIMATE, OUTPUT_LIMIT, PRICING, config)
            except AppError as error:
                return error.info["code"]
            return "reserved"

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(reserve_concurrently, jobs))

    assert sorted(results) == ["COMPANY_AI_BUDGET_EXCEEDED", "reserved"]
    states = [_attempt(engine, job)["usage_state"] for job in jobs]
    assert sorted(states) == ["not_started", "reserved"]


@pytest.mark.parametrize("period", ["daily", "monthly"])
def test_자정을_넘겨_예약해도_시도_시작일의_예산을_검사한다(
    company_budget_case, period
):
    engine, config, actors, company_id, _, _ = company_budget_case
    boundary = datetime(2026, 3, 2 if period == "daily" else 1, tzinfo=UTC)
    started_at = boundary - timedelta(seconds=1)
    _set_company_budget(
        config,
        company_id,
        REQUEST_COST if period == "daily" else REQUEST_COST * 3,
        REQUEST_COST if period == "monthly" else REQUEST_COST * 3,
    )
    _add_usage(
        engine,
        company_id,
        actors[0],
        state="confirmed",
        cost=REQUEST_COST,
        started_at=started_at,
    )
    job = _new_job(engine, company_id, actors[1])
    with engine.begin() as connection:
        UnitOfWork(connection).change(
            "job_attempts", {"id": job["attempt_id"]}, started_at=started_at
        )

    with pytest.raises(AppError) as error:
        _reserve(engine, job, config, timestamp=boundary)

    assert error.value.info["code"] == "COMPANY_AI_BUDGET_EXCEEDED"
    assert _attempt(engine, job)["usage_state"] == "not_started"
    assert _attempt(engine, job)["reserved_cost_microusd"] is None


def test_UTC_일월_경계이전의_예약은_새_기간에_합산하지_않는다(
    company_budget_case,
):
    engine, config, actors, company_id, _, _ = company_budget_case
    boundary = datetime(2026, 3, 1, tzinfo=UTC)
    _add_usage(
        engine,
        company_id,
        actors[0],
        state="confirmed",
        cost=REQUEST_COST * 2,
        started_at=boundary - timedelta(microseconds=1),
    )
    job = _new_job(engine, company_id, actors[1])

    with engine.begin() as connection:
        UnitOfWork(connection).change(
            "job_attempts", {"id": job["attempt_id"]}, started_at=boundary
        )
    _reserve(engine, job, config, timestamp=boundary)

    assert _attempt(engine, job)["usage_state"] == "reserved"
