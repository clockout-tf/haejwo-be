"""업무 실행 모듈의 데이터 조회."""

from datetime import datetime
from typing import NamedTuple

import sqlalchemy as sa

from app.platform.database.store import UnitOfWork


class AiUsageTotals(NamedTuple):
    """소유자별 사용량과 같은 기간에 소유자가 확인되지 않은 시도 수."""

    input_tokens: int
    output_tokens: int
    confirmed_cost_microusd: int
    reserved_cost_microusd: int
    unknown_attempt_count: int
    unattributed_attempt_count: int = 0


def load_ai_usage_totals(
    unit_of_work: UnitOfWork,
    user_id: str,
    period_start: datetime,
    period_end: datetime,
    as_of: datetime,
) -> AiUsageTotals:
    """동일 트랜잭션에서 개인 사용량과 미귀속 건수를 조회한다."""
    attempts = unit_of_work.table("job_attempts")
    valid_period = _valid_usage_period(attempts, period_start, period_end, as_of)
    missing = unit_of_work.connection.execute(
        sa.select(sa.func.count())
        .select_from(attempts)
        .where(
            valid_period,
            attempts.c.usage_state.in_(["confirmed", "reserved", "unknown"]),
            attempts.c.usage_user_id.is_(None),
            attempts.c.usage_company_id.is_(None),
        )
    ).scalar_one()
    totals = _sum_usage(
        unit_of_work, attempts, valid_period & (attempts.c.usage_user_id == user_id)
    )
    return totals._replace(unattributed_attempt_count=int(missing))


def load_company_ai_usage_totals(
    unit_of_work: UnitOfWork,
    company_id: str,
    period_start: datetime,
    period_end: datetime,
    as_of: datetime,
) -> AiUsageTotals:
    """직원의 현재 소속과 무관하게 회사에 귀속된 시도를 조회한다."""
    attempts = unit_of_work.table("job_attempts")
    valid_period = _valid_usage_period(attempts, period_start, period_end, as_of)
    return _sum_usage(
        unit_of_work,
        attempts,
        valid_period & (attempts.c.usage_company_id == company_id),
    )


def _valid_usage_period(
    attempts: sa.Table, period_start: datetime, period_end: datetime, as_of: datetime
) -> sa.ColumnElement[bool]:
    return sa.and_(
        attempts.c.started_at >= period_start,
        attempts.c.started_at < period_end,
        attempts.c.access_state == "active",
        attempts.c.expires_at > as_of,
    )


def _sum_usage(
    unit_of_work: UnitOfWork, attempts: sa.Table, attributed: sa.ColumnElement[bool]
) -> AiUsageTotals:
    sums = (
        unit_of_work.connection.execute(
            sa.select(
                sa.func.coalesce(
                    sa.func.sum(
                        sa.case(
                            (
                                attempts.c.usage_state == "confirmed",
                                attempts.c.actual_input_tokens,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ).label("input_tokens"),
                sa.func.coalesce(
                    sa.func.sum(
                        sa.case(
                            (
                                attempts.c.usage_state == "confirmed",
                                attempts.c.actual_output_tokens,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ).label("output_tokens"),
                sa.func.coalesce(
                    sa.func.sum(
                        sa.case(
                            (
                                attempts.c.usage_state == "confirmed",
                                attempts.c.actual_cost_microusd,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ).label("confirmed_cost"),
                sa.func.coalesce(
                    sa.func.sum(
                        sa.case(
                            (
                                attempts.c.usage_state.in_(["reserved", "unknown"]),
                                attempts.c.reserved_cost_microusd,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ).label("reserved_cost"),
                sa.func.count()
                .filter(attempts.c.usage_state == "unknown")
                .label("unknown_count"),
            ).where(attributed)
        )
        .mappings()
        .one()
    )
    return AiUsageTotals(
        input_tokens=int(sums["input_tokens"]),
        output_tokens=int(sums["output_tokens"]),
        confirmed_cost_microusd=int(sums["confirmed_cost"]),
        reserved_cost_microusd=int(sums["reserved_cost"]),
        unknown_attempt_count=int(sums["unknown_count"]),
    )


def company_work_counts(
    u: UnitOfWork, company_id: str, org_id: str | None, start: datetime, end: datetime
) -> dict[str, int]:
    """Count each workflow created in the half-open interval by its latest run status."""
    work = u.table("workflows")
    runs = u.table("workflow_runs")
    latest_status = (
        sa.select(runs.c.status)
        .where(runs.c.workflow_id == work.c.id, runs.c.owner_company_id == company_id)
        .order_by(runs.c.created_at.desc(), runs.c.id.desc())
        .limit(1)
        .correlate(work)
        .scalar_subquery()
    )
    selected = sa.select(
        sa.func.coalesce(latest_status, "unassigned").label("status")
    ).where(
        work.c.owner_company_id == company_id,
        work.c.created_at >= start,
        work.c.created_at < end,
    )
    if org_id is not None:
        selected = selected.where(work.c.work_context["org_id"].as_string() == org_id)
    statuses = selected.subquery()
    counts = sa.select(statuses.c.status, sa.func.count()).group_by(statuses.c.status)
    return {status: count for status, count in u.connection.execute(counts)}
