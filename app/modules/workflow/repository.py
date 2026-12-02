"""업무 실행 모듈의 데이터 조회."""

from datetime import datetime
from typing import NamedTuple

import sqlalchemy as sa

from app.platform.database.store import UnitOfWork


class AiUsageTotals(NamedTuple):
    """개인 사용량과 같은 기간에 소유자가 확인되지 않은 시도 수."""

    input_tokens: int
    output_tokens: int
    confirmed_cost_microusd: int
    reserved_cost_microusd: int
    unknown_attempt_count: int
    unattributed_attempt_count: int


def load_ai_usage_totals(
    unit_of_work: UnitOfWork,
    user_id: str,
    period_start: datetime,
    period_end: datetime,
    as_of: datetime,
) -> AiUsageTotals:
    """동일 트랜잭션에서 개인 사용량과 미귀속 건수를 조회한다."""
    attempts = unit_of_work.table("job_attempts")
    valid_period = sa.and_(
        attempts.c.started_at >= period_start,
        attempts.c.started_at < period_end,
        attempts.c.access_state == "active",
        attempts.c.expires_at > as_of,
    )
    attributed = sa.and_(valid_period, attempts.c.usage_user_id == user_id)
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
    missing = unit_of_work.connection.execute(
        sa.select(sa.func.count())
        .select_from(attempts)
        .where(
            valid_period,
            attempts.c.usage_state.in_(["confirmed", "reserved", "unknown"]),
            attempts.c.usage_user_id.is_(None),
        )
    ).scalar_one()
    return AiUsageTotals(
        input_tokens=int(sums["input_tokens"]),
        output_tokens=int(sums["output_tokens"]),
        confirmed_cost_microusd=int(sums["confirmed_cost"]),
        reserved_cost_microusd=int(sums["reserved_cost"]),
        unknown_attempt_count=int(sums["unknown_count"]),
        unattributed_attempt_count=int(missing),
    )
