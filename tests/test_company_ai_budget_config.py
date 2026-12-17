"""회사 AI 예산 환경 설정의 fail-closed 입력을 검증한다."""

import pytest
from pydantic import ValidationError

from app.core.config import Config


def test_빈_회사_예산_환경값은_미설정으로_읽는다(monkeypatch):
    monkeypatch.setenv("AI_COMPANY_DAILY_COST_LIMIT_MICROUSD", "")
    monkeypatch.setenv("AI_COMPANY_MONTHLY_COST_LIMIT_MICROUSD", "")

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

    assert config.ai_company_daily_cost_limit_microusd is None
    assert config.ai_company_monthly_cost_limit_microusd is None


@pytest.mark.parametrize(
    ("environment_name", "other_environment_name"),
    [
        (
            "AI_COMPANY_DAILY_COST_LIMIT_MICROUSD",
            "AI_COMPANY_MONTHLY_COST_LIMIT_MICROUSD",
        ),
        (
            "AI_COMPANY_MONTHLY_COST_LIMIT_MICROUSD",
            "AI_COMPANY_DAILY_COST_LIMIT_MICROUSD",
        ),
    ],
)
def test_잘못된_회사_예산_환경값은_설정오류로_거절한다(
    monkeypatch, environment_name, other_environment_name
):
    monkeypatch.setenv(environment_name, "not-a-number")
    monkeypatch.setenv(other_environment_name, "")

    with pytest.raises(ValidationError):
        Config(_env_file=None, app_env="test", use_test_adapters=True)
