"""AI 예산 계산의 모듈 의존 방향을 검증한다."""

import ast
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.core.config import Config
from app.core.exceptions import AppError
from app.modules.workflow import register_job
from app.modules.workflow.ai_usage import reserve
from app.platform.database.schema import metadata
from app.platform.database.store import UnitOfWork
from app.workers.engine import claim

TEST_PRICING = {
    "model": "test-model",
    "input_price": 10_000_000,
    "output_price": 10_000_000,
    "estimate_basis": "test",
}
INPUT_ESTIMATE = 100
OUTPUT_LIMIT = 100
CANDIDATE_COST = 2_000


def _cost_fixture(database_url):
    engine = sa.create_engine(database_url)
    metadata.create_all(engine)
    owner_id, other_user_id = str(uuid4()), str(uuid4())
    with engine.begin() as connection:
        u = UnitOfWork(connection)
        for user_id, suffix in ((owner_id, "owner"), (other_user_id, "other")):
            u.add(
                "users",
                id=user_id,
                google_sub=f"ai-budget-{user_id}",
                email=f"{suffix}-{user_id}@example.test",
                display_name=suffix,
                status="active",
                state_version=0,
            )
    config = Config(
        _env_file=None,
        app_env="test",
        use_test_adapters=True,
        database_url=database_url,
        document_index_backend="memory",
        session_secret="test-session-secret",
        cookie_secure=False,
    )
    runtime = SimpleNamespace(engine=engine, config=config)
    return engine, runtime, owner_id, other_user_id


def _new_running_job(runtime, owner_id):
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        job = register_job(
            u,
            "check_report",
            str(uuid4()),
            owner_id,
            effect_key=f"ai-budget-test:{uuid4()}",
        )
    claimed = claim(runtime, job["id"], "ai-budget-test-worker")
    assert claimed is not None
    return claimed


def _record_usage(
    runtime,
    owner_id,
    *,
    state,
    cost,
    started_at=None,
):
    job = _new_running_job(runtime, owner_id)
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        started_at = started_at or u.timestamp
        values = {
            "usage_state": state,
            "started_at": started_at,
            "input_token_estimate": INPUT_ESTIMATE,
            "output_token_limit": OUTPUT_LIMIT,
            "reserved_cost_microusd": cost,
            "pricing_snapshot": TEST_PRICING,
        }
        if state == "confirmed":
            values.update(
                actual_input_tokens=1,
                actual_output_tokens=1,
                actual_cost_microusd=cost,
            )
        elif state == "unknown":
            values["effect_started_at"] = started_at
        u.change("job_attempts", {"id": job["attempt_id"]}, **values)
        u.change(
            "jobs",
            {"id": job["id"]},
            status="succeeded",
            lease_owner=None,
            lease_until=None,
        )


def _reserve(runtime, job, *, timestamp=None):
    with runtime.engine.begin() as connection:
        u = UnitOfWork(connection)
        if timestamp is not None:
            u.timestamp = timestamp
        reserve(
            u,
            job,
            INPUT_ESTIMATE,
            OUTPUT_LIMIT,
            TEST_PRICING,
            runtime.config,
        )


def test_운영_환경은_일월_ai_비용_한도_설정없이는_시작할수없다() -> None:
    config = Config(_env_file=None, app_env="production")

    with pytest.raises(RuntimeError, match="AI 일·월 사용자 비용 한도 설정"):
        config.validate_runtime()


def test_실제_openai를_사용하는_개발환경도_일월_ai_비용_한도가_필요하다() -> None:
    config = Config(
        _env_file=None,
        app_env="development",
        use_test_adapters=False,
        openai_api_key="fixture-key",
    )

    with pytest.raises(RuntimeError, match="AI 일·월 사용자 비용 한도"):
        config.validate_runtime()


def test_예산_계산은_업무_모듈에_의존하지_않는다() -> None:
    source = Path(__file__).resolve().parents[1] / "app/core/ai_budget.py"
    tree = ast.parse(source.read_text(encoding="utf-8"))
    imports = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imports.append(node.module)
            if node.module == "app":
                imports.extend(f"app.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Import):
            imports.extend(alias.name for alias in node.names)
    assert not any(
        name == "app.modules" or name.startswith("app.modules.") for name in imports
    )


def test_단일_요청은_한도이내여도_기존_확정비용을_합산해_초과를_거절한다(
    postgres_database_url,
):
    engine, runtime, owner_id, _ = _cost_fixture(postgres_database_url)
    try:
        runtime.config.ai_daily_cost_limit_microusd = CANDIDATE_COST
        runtime.config.ai_monthly_cost_limit_microusd = CANDIDATE_COST
        _record_usage(runtime, owner_id, state="confirmed", cost=10_000)
        job = _new_running_job(runtime, owner_id)

        with pytest.raises(AppError) as error:
            _reserve(runtime, job)

        assert error.value.info["code"] == "AI_COST_LIMIT"
    finally:
        engine.dispose()


def test_일간_월간_비용은_reserved와_unknown_예약액을_모두_합산한다(
    postgres_database_url,
):
    engine, runtime, owner_id, _ = _cost_fixture(postgres_database_url)
    try:
        runtime.config.ai_daily_cost_limit_microusd = 14_000
        runtime.config.ai_monthly_cost_limit_microusd = 14_000
        _record_usage(runtime, owner_id, state="reserved", cost=8_000)
        _record_usage(runtime, owner_id, state="unknown", cost=12_000)
        job = _new_running_job(runtime, owner_id)

        with pytest.raises(AppError) as error:
            _reserve(runtime, job)

        assert error.value.info["code"] == "AI_COST_LIMIT"
    finally:
        engine.dispose()


def test_사용자별_비용상한은_다른_사용자의_예약액을_합산하지_않는다(
    postgres_database_url,
):
    engine, runtime, owner_id, other_user_id = _cost_fixture(postgres_database_url)
    try:
        runtime.config.ai_daily_cost_limit_microusd = CANDIDATE_COST
        runtime.config.ai_monthly_cost_limit_microusd = CANDIDATE_COST
        _record_usage(runtime, other_user_id, state="confirmed", cost=50_000)
        job = _new_running_job(runtime, owner_id)

        _reserve(runtime, job)

        with engine.begin() as connection:
            attempt = UnitOfWork(connection).get("job_attempts", job["attempt_id"])
        assert attempt["usage_state"] == "reserved"
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("daily_limit", "monthly_limit"),
    [(CANDIDATE_COST, 12_000), (12_000, CANDIDATE_COST)],
)
def test_UTC_일월_경계는_직전_기간의_비용을_제외한다(
    postgres_database_url, daily_limit, monthly_limit
):
    engine, runtime, owner_id, _ = _cost_fixture(postgres_database_url)
    try:
        runtime.config.ai_daily_cost_limit_microusd = daily_limit
        runtime.config.ai_monthly_cost_limit_microusd = monthly_limit
        _record_usage(
            runtime,
            owner_id,
            state="confirmed",
            cost=10_000,
            started_at=datetime(2026, 2, 28, 23, 59, 59, 999999, tzinfo=UTC),
        )
        job = _new_running_job(runtime, owner_id)

        _reserve(runtime, job, timestamp=datetime(2026, 3, 1, tzinfo=UTC))

        with engine.begin() as connection:
            attempt = UnitOfWork(connection).get("job_attempts", job["attempt_id"])
        assert attempt["usage_state"] == "reserved"
    finally:
        engine.dispose()
