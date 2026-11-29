"""Durable per-Job budget in micro-USD; unknown usage retains its reservation."""

from typing import Literal, NotRequired, Protocol, TypeAlias, TypedDict

from app.core.exceptions import AppError as AppError
from app.core.exceptions import require
from app.platform.database.store import UnitOfWork

LIMIT = 300_000
OUTPUT_LIMIT = 8000

AIUsageRole: TypeAlias = Literal["generation", "review"]
JSONScalar: TypeAlias = str | int | float | bool | None
JSONValue: TypeAlias = JSONScalar | list["JSONValue"] | dict[str, "JSONValue"]


class PricingSnapshot(TypedDict):
    model: str
    input_price: int
    output_price: int
    estimate_basis: str
    context_limit: NotRequired[int]


class AIConfig(Protocol):
    generation_model: str
    review_model: str
    review_ai_context_limit: int
    ai_context_limit: int
    review_ai_input_price_microusd_per_million: int
    ai_input_price_microusd_per_million: int
    review_ai_output_price_microusd_per_million: int
    ai_output_price_microusd_per_million: int
    openai_api_key: str


class JobIdentity(TypedDict):
    id: str
    lease_epoch: int
    attempt_id: str


def budget_cost(input_tokens: int, output_tokens: int, pricing: PricingSnapshot) -> int:
    require(
        type(input_tokens) is int
        and type(output_tokens) is int
        and input_tokens >= 0
        and output_tokens >= 0,
        "INVALID_CONTENT",
        422,
    )
    return (
        input_tokens * pricing["input_price"]
        + output_tokens * pricing["output_price"]
        + 999_999
    ) // 1_000_000


def estimate_request(
    config: AIConfig,
    model: str,
    payload: dict[str, JSONValue],
    schema: dict[str, JSONValue],
    instruction: str,
    *,
    role: AIUsageRole | None = None,
) -> tuple[int, int, PricingSnapshot]:
    import json

    # Upper-bound estimate; no model tokenizer or pricing guesses.
    require(
        model in {config.generation_model, config.review_model},
        "AI_PROVIDER_CONFIG_UNAVAILABLE",
        503,
    )
    if role is None:
        role = (
            "review"
            if model == config.review_model and model != config.generation_model
            else "generation"
        )
    require(role in {"generation", "review"}, "AI_PROVIDER_CONFIG_UNAVAILABLE", 503)
    configured_model = (
        config.review_model if role == "review" else config.generation_model
    )
    require(model == configured_model, "AI_PROVIDER_CONFIG_UNAVAILABLE", 503)
    review = role == "review"
    context = config.review_ai_context_limit if review else config.ai_context_limit
    input_price = (
        config.review_ai_input_price_microusd_per_million
        if review
        else config.ai_input_price_microusd_per_million
    )
    output_price = (
        config.review_ai_output_price_microusd_per_million
        if review
        else config.ai_output_price_microusd_per_million
    )
    require(
        config.openai_api_key
        and context > OUTPUT_LIMIT
        and input_price > 0
        and output_price > 0,
        "AI_PROVIDER_CONFIG_UNAVAILABLE",
        503,
    )
    estimate = (
        len(json.dumps(payload, ensure_ascii=False).encode())
        + len(json.dumps(schema).encode())
        + len(instruction.encode())
        + 4096
    )
    require(estimate <= min(64000, context - OUTPUT_LIMIT), "AI_INPUT_LIMIT", 422)
    pricing = {
        "model": model,
        "input_price": input_price,
        "output_price": output_price,
        "estimate_basis": "utf8_bytes_with_schema_and_instruction",
        "context_limit": context,
    }
    require(budget_cost(estimate, OUTPUT_LIMIT, pricing) <= LIMIT, "AI_COST_LIMIT")
    return estimate, OUTPUT_LIMIT, pricing


def reserve(
    u: UnitOfWork,
    job: JobIdentity,
    input_estimate: int,
    output_limit: int,
    pricing: PricingSnapshot,
) -> None:
    from app.modules.workflow.ai_usage import reserve as operation

    return operation(u, job, input_estimate, output_limit, pricing)


def record_usage(
    u: UnitOfWork,
    job: JobIdentity,
    input_tokens: int | None,
    output_tokens: int | None,
    provider_id: str | None,
) -> bool:
    from app.modules.workflow.ai_usage import record_usage as operation

    return operation(u, job, input_tokens, output_tokens, provider_id)


def failed_usage(u: UnitOfWork, attempt_id: str) -> None:
    from app.modules.workflow.ai_usage import failed_usage as operation

    return operation(u, attempt_id)
