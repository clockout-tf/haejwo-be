"""Workflow-owned reservation and usage state for model-call attempts."""

from datetime import datetime, timedelta, timezone

import sqlalchemy as sa

from app.core.ai_budget import LIMIT, JobIdentity, PricingSnapshot, budget_cost
from app.core.config import Config
from app.core.exceptions import AppError, require
from app.modules.auth import user_by_id
from app.platform.database.store import UnitOfWork


def reserve(
    u: UnitOfWork,
    job: JobIdentity,
    input_estimate: int,
    output_limit: int,
    pricing: PricingSnapshot,
    config: Config,
) -> None:
    current = u.get("jobs", job["id"], lock=True)
    require(
        current["status"] == "running" and current["lease_epoch"] == job["lease_epoch"],
        "INVALID_STATE",
    )
    attempt = u.get("job_attempts", job["attempt_id"], lock=True)
    require(
        attempt["job_id"] == current["id"]
        and attempt["usage_state"] in {None, "not_started"},
        "INVALID_STATE",
    )
    spent = 0
    for old in u.rows("job_attempts", job_id=current["id"], live=False):
        if old["id"] == attempt["id"] or old["usage_state"] == "not_started":
            continue
        if old["pricing_snapshot"] is not None:
            require(
                old["pricing_snapshot"] == pricing,
                "AI_PROVIDER_CONFIG_UNAVAILABLE",
                503,
            )
        if old["usage_state"] == "confirmed":
            require(
                old["actual_cost_microusd"] is not None,
                "AI_PROVIDER_CONFIG_UNAVAILABLE",
                503,
            )
            spent += old["actual_cost_microusd"]
        elif old["usage_state"] in {"reserved", "unknown"} or old["effect_started_at"]:
            require(
                old["reserved_cost_microusd"] is not None,
                "AI_PROVIDER_CONFIG_UNAVAILABLE",
                503,
            )
            spent += old["reserved_cost_microusd"]
    cost = budget_cost(input_estimate, output_limit, pricing)
    require(spent + cost <= LIMIT, "AI_COST_LIMIT")
    daily_start, daily_end = _daily_period(attempt["started_at"])
    monthly_start, monthly_end = _monthly_period(attempt["started_at"])
    if company_id := current.get("owner_company_id"):
        _reserve_company_budget(
            u,
            attempt,
            company_id,
            current.get("actor_user_id"),
            cost,
            daily_start,
            daily_end,
            monthly_start,
            monthly_end,
            config,
        )
    else:
        _reserve_user_budget(
            u,
            attempt,
            current["owner_id"],
            cost,
            daily_start,
            daily_end,
            monthly_start,
            monthly_end,
            config,
        )
    u.change(
        "job_attempts",
        {"id": attempt["id"]},
        input_token_estimate=input_estimate,
        output_token_limit=output_limit,
        reserved_cost_microusd=cost,
        pricing_snapshot=pricing,
        usage_state="reserved",
    )


def _daily_period(timestamp: datetime) -> tuple[datetime, datetime]:
    start = timestamp.astimezone(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return start, start + timedelta(days=1)


def _monthly_period(timestamp: datetime) -> tuple[datetime, datetime]:
    start = timestamp.astimezone(timezone.utc).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0
    )
    if start.month == 12:
        end = start.replace(year=start.year + 1, month=1)
    else:
        end = start.replace(month=start.month + 1)
    return start, end


def _user_cost(
    u: UnitOfWork, user_id: str, period_start: datetime, period_end: datetime
) -> int:
    attempts = u.table("job_attempts")
    cost = sa.func.sum(
        sa.case(
            (attempts.c.usage_state == "confirmed", attempts.c.actual_cost_microusd),
            (
                attempts.c.usage_state.in_(["reserved", "unknown"]),
                attempts.c.reserved_cost_microusd,
            ),
            else_=0,
        )
    )
    total = u.connection.execute(
        sa.select(sa.func.coalesce(cost, 0)).where(
            attempts.c.usage_user_id == user_id,
            attempts.c.started_at >= period_start,
            attempts.c.started_at < period_end,
        )
    ).scalar_one()
    return int(total)


def _reserve_user_budget(
    u: UnitOfWork,
    attempt: dict,
    user_id: str,
    cost: int,
    daily_start: datetime,
    daily_end: datetime,
    monthly_start: datetime,
    monthly_end: datetime,
    config: Config,
) -> None:
    require(
        attempt["usage_user_id"] == user_id and attempt["usage_company_id"] is None,
        "INVALID_STATE",
    )
    require(
        config.ai_daily_cost_limit_microusd is not None
        and config.ai_monthly_cost_limit_microusd is not None,
        "AI_PROVIDER_CONFIG_UNAVAILABLE",
        503,
    )
    user_by_id(u, user_id, lock=True)
    daily_spent = _user_cost(u, user_id, daily_start, daily_end)
    monthly_spent = _user_cost(u, user_id, monthly_start, monthly_end)
    require(
        daily_spent + cost <= config.ai_daily_cost_limit_microusd
        and monthly_spent + cost <= config.ai_monthly_cost_limit_microusd,
        "AI_COST_LIMIT",
    )


def _reserve_company_budget(
    u: UnitOfWork,
    attempt: dict,
    company_id: str,
    actor_user_id: str | None,
    cost: int,
    daily_start: datetime,
    daily_end: datetime,
    monthly_start: datetime,
    monthly_end: datetime,
    config: Config,
) -> None:
    budget = config.ai_company_budgets.get(company_id)
    daily_limit = budget.daily_limit_microusd if budget else None
    monthly_limit = budget.monthly_limit_microusd if budget else None
    if daily_limit is None or monthly_limit is None:
        raise _company_budget_error(
            "COMPANY_AI_BUDGET_CONFIG_UNAVAILABLE",
            503,
            "회사 AI 예산 한도를 확인할 수 없습니다.",
        )
    require(
        attempt["usage_company_id"] == company_id
        and attempt["usage_user_id"] is None
        and actor_user_id is not None
        and attempt["usage_actor_user_id"] == actor_user_id,
        "INVALID_STATE",
    )
    company = u.get("companies", company_id, lock=True)
    require(company["status"] == "active", "RESOURCE_NOT_FOUND", 404)
    daily_spent = _company_cost(u, company_id, daily_start, daily_end)
    monthly_spent = _company_cost(u, company_id, monthly_start, monthly_end)
    if daily_spent + cost > daily_limit:
        raise _company_budget_error(
            "COMPANY_AI_BUDGET_EXCEEDED",
            409,
            "회사 AI 일간 예산 한도를 초과했습니다.",
        )
    if monthly_spent + cost > monthly_limit:
        raise _company_budget_error(
            "COMPANY_AI_BUDGET_EXCEEDED",
            409,
            "회사 AI 월간 예산 한도를 초과했습니다.",
        )


def _company_budget_error(code: str, status: int, message: str) -> AppError:
    return AppError(
        code,
        status,
        message,
        owner="operator",
        retryable=False,
        auto_retry=False,
    )


def _company_cost(
    u: UnitOfWork, company_id: str, period_start: datetime, period_end: datetime
) -> int:
    attempts = u.table("job_attempts")
    charged_cost = sa.case(
        (attempts.c.usage_state == "confirmed", attempts.c.actual_cost_microusd),
        (
            attempts.c.usage_state.in_(["reserved", "unknown"]),
            attempts.c.reserved_cost_microusd,
        ),
        else_=0,
    )
    total = u.connection.execute(
        sa.select(sa.func.coalesce(sa.func.sum(charged_cost), 0)).where(
            attempts.c.usage_company_id == company_id,
            attempts.c.started_at >= period_start,
            attempts.c.started_at < period_end,
        )
    ).scalar_one()
    return int(total)


def request_started(u: UnitOfWork, job: JobIdentity) -> None:
    """Record the real provider boundary after all local setup has succeeded."""
    attempt = u.get("job_attempts", job["attempt_id"], lock=True)
    require(
        attempt["job_id"] == job["id"]
        and attempt["lease_epoch"] == job["lease_epoch"]
        and attempt["usage_state"] == "reserved"
        and attempt["effect_started_at"] is None,
        "INVALID_STATE",
    )
    u.change(
        "job_attempts",
        {"id": attempt["id"]},
        effect_started_at=u.timestamp,
    )


def record_usage(
    u: UnitOfWork,
    job: JobIdentity,
    input_tokens: int | None,
    output_tokens: int | None,
    provider_id: str | None,
) -> bool:
    attempt = u.get("job_attempts", job["attempt_id"], lock=True)
    require(
        attempt["job_id"] == job["id"] and attempt["lease_epoch"] == job["lease_epoch"],
        "INVALID_STATE",
    )
    if attempt["usage_state"] == "confirmed":
        same_response = (
            attempt["actual_input_tokens"] == input_tokens
            and attempt["actual_output_tokens"] == output_tokens
            and attempt["provider_result_ref"] == provider_id
        )
        require(same_response, "INVALID_STATE")
        return attempt["actual_cost_microusd"] <= attempt["reserved_cost_microusd"]
    require(attempt["usage_state"] == "reserved", "INVALID_STATE")
    values = {"provider_result_ref": provider_id}
    if (
        type(input_tokens) is int
        and type(output_tokens) is int
        and input_tokens >= 0
        and output_tokens >= 0
    ):
        cost = budget_cost(input_tokens, output_tokens, attempt["pricing_snapshot"])
        values.update(
            usage_state="confirmed",
            actual_input_tokens=input_tokens,
            actual_output_tokens=output_tokens,
            actual_cost_microusd=cost,
        )
    else:
        values["usage_state"] = "unknown"
    u.change("job_attempts", {"id": attempt["id"]}, **values)
    return values.get("actual_cost_microusd", 0) <= attempt["reserved_cost_microusd"]


def failed_usage(u: UnitOfWork, attempt_id: str) -> None:
    attempt = u.get("job_attempts", attempt_id)
    # Claim-time state is preserved even when preparation or estimation failed.
    if attempt["usage_state"] is None:
        return
    if attempt["usage_state"] == "reserved":
        u.change(
            "job_attempts",
            {"id": attempt_id},
            usage_state="unknown" if attempt["effect_started_at"] else "not_started",
        )
