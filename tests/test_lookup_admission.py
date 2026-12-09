"""Redis 기반 공통 가입자 검색 제한의 원자성과 기간 경계를 검증한다."""

import asyncio
from uuid import uuid4

import pytest
from redis.asyncio import Redis

from app.core.config import Config
from app.platform.lookup_admission import (
    DAY_MILLISECONDS,
    LookupAdmission,
    _key,
)
from app.platform.observability import Telemetry


@pytest.mark.asyncio
async def test_동시_검색요청은_계정별_분당한도를_원자적으로_적용한다(
    isolated_redis_url,
):
    telemetry = Telemetry(Config(_env_file=None, app_env="test"))
    admission = LookupAdmission.from_url(
        isolated_redis_url, telemetry, per_minute_limit=10, per_day_limit=100
    )
    user_id = str(uuid4())
    try:
        decisions = await asyncio.gather(
            *(admission.admit(user_id, "lookupReviewer") for _ in range(20))
        )
    finally:
        await admission.close()

    assert sum(decision.allowed for decision in decisions) == 10
    limited = [decision for decision in decisions if not decision.allowed]
    assert len(limited) == 10
    assert all(decision.retry_after_seconds >= 1 for decision in limited)


@pytest.mark.asyncio
async def test_분당_및_하루_한도는_슬라이딩_윈도우_만료기록을_제거한다(
    isolated_redis_url,
):
    redis = Redis.from_url(isolated_redis_url, decode_responses=True)
    user_id = str(uuid4())
    key = _key(user_id)
    seconds, microseconds = await redis.time()
    now_ms = seconds * 1000 + microseconds // 1000
    await redis.zadd(
        key,
        {
            "minute-expired": now_ms - 60_001,
            "day-expired": now_ms - DAY_MILLISECONDS - 1,
        },
    )
    await redis.aclose()

    telemetry = Telemetry(Config(_env_file=None, app_env="test"))
    admission = LookupAdmission.from_url(
        isolated_redis_url, telemetry, per_minute_limit=1, per_day_limit=2
    )
    try:
        decision = await admission.admit(user_id, "adminLookupMember")
    finally:
        await admission.close()

    assert decision.allowed is True


@pytest.mark.asyncio
async def test_하루한도_초과는_분당한도가_남아도_차단한다(isolated_redis_url):
    telemetry = Telemetry(Config(_env_file=None, app_env="test"))
    admission = LookupAdmission.from_url(
        isolated_redis_url, telemetry, per_minute_limit=10, per_day_limit=2
    )
    try:
        user_id = str(uuid4())
        first = await admission.admit(user_id, "adminLookupMember")
        second = await admission.admit(user_id, "lookupReviewer")
        third = await admission.admit(user_id, "adminLookupMember")
    finally:
        await admission.close()

    assert first.allowed and second.allowed
    assert third.allowed is False
    assert third.retry_after_seconds >= 1
