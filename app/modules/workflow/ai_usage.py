"""Workflow-owned reservation and usage state for model-call attempts."""

from app.core.ai_budget import LIMIT, JobIdentity, PricingSnapshot, budget_cost
from app.core.exceptions import require
from app.platform.database.store import UnitOfWork


def reserve(
    u: UnitOfWork,
    job: JobIdentity,
    input_estimate: int,
    output_limit: int,
    pricing: PricingSnapshot,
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
            require(
                old["actual_cost_microusd"] <= old["reserved_cost_microusd"],
                "AI_COST_LIMIT",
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
    u.change(
        "job_attempts",
        {"id": attempt["id"]},
        input_token_estimate=input_estimate,
        output_token_limit=output_limit,
        reserved_cost_microusd=cost,
        pricing_snapshot=pricing,
        usage_state="reserved",
    )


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
