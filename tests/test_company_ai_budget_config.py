"""회사 AI 예산 환경 설정의 fail-closed 입력을 검증한다."""

import pytest
from pydantic import ValidationError

from app.core.config import Config


def test_빈_회사별_예산_매핑은_회사별_한도_미설정으로_읽는다(monkeypatch):
    monkeypatch.setenv("AI_COMPANY_BUDGETS", "{}")

    config = Config(
        _env_file=None,
        app_env="production",
        database_url="postgresql+psycopg://app:secret@db.example/app?sslmode=verify-full",
        redis_url="rediss://redis.example/0?ssl_cert_reqs=required&ssl_check_hostname=true",
        elasticsearch_url="https://search.example",
        origin="https://member.example",
        session_secret="synthetic-production-session-secret",
        google_client_id="synthetic-client-id",
        google_client_secret="synthetic-client-secret",
        ai_daily_cost_limit_microusd=1,
        ai_monthly_cost_limit_microusd=1,
    )
    config.validate_runtime()

    assert config.ai_company_budgets == {}


def test_회사별_예산_JSON을_회사_ID별_타입으로_검증한다(monkeypatch):
    company_id = "f68e3a5a-cf2b-4d6a-bc3a-69b9acdc81ad"
    monkeypatch.setenv(
        "AI_COMPANY_BUDGETS",
        f'{{"{company_id}":{{"daily_limit_microusd":100,"monthly_limit_microusd":200}}}}',
    )

    budget = Config(_env_file=None).ai_company_budgets[company_id]

    assert budget.daily_limit_microusd == 100
    assert budget.monthly_limit_microusd == 200


@pytest.mark.parametrize(
    "budget_json",
    [
        '{"f68e3a5a-cf2b-4d6a-bc3a-69b9acdc81ad":{"daily_limit_microusd":"secret-value"}}',
        '{"f68e3a5a-cf2b-4d6a-bc3a-69b9acdc81ad":{"daily_limit_microusd":0}}',
        '{"f68e3a5a-cf2b-4d6a-bc3a-69b9acdc81ad":{"daily_limit_microusd":1,"extra":2}}',
    ],
)
def test_잘못된_회사별_예산_매핑은_값을_노출하지_않고_거절한다(
    monkeypatch, budget_json
):
    monkeypatch.setenv("AI_COMPANY_BUDGETS", budget_json)

    with pytest.raises(ValidationError) as error:
        Config(_env_file=None, app_env="test", use_test_adapters=True)

    assert "secret-value" not in str(error.value)
