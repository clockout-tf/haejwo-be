"""Redis 기반 계정별 공통 사용자 검색 제한."""

from dataclasses import dataclass
from time import monotonic
from uuid import uuid4

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError

from app.platform.observability import Telemetry

MINUTE_MILLISECONDS = 60_000
DAY_MILLISECONDS = 86_400_000

_ADMIT = """
local time = redis.call('TIME')
local now = tonumber(time[1]) * 1000 + math.floor(tonumber(time[2]) / 1000)
local minute_limit = tonumber(ARGV[1])
local day_limit = tonumber(ARGV[2])
local minute_window = tonumber(ARGV[3])
local day_window = tonumber(ARGV[4])
local minute_cutoff = now - minute_window
local day_cutoff = now - day_window

redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', day_cutoff)
local minute_count = redis.call(
  'ZCOUNT', KEYS[1], '(' .. minute_cutoff, '+inf'
)
local day_count = redis.call('ZCARD', KEYS[1])
local retry_after = 0

if minute_count >= minute_limit then
  local oldest = redis.call(
    'ZRANGEBYSCORE', KEYS[1], '(' .. minute_cutoff, '+inf',
    'WITHSCORES', 'LIMIT', 0, 1
  )
  retry_after = math.max(
    retry_after,
    math.ceil((tonumber(oldest[2]) + minute_window - now) / 1000)
  )
end

if day_count >= day_limit then
  local oldest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
  retry_after = math.max(
    retry_after,
    math.ceil((tonumber(oldest[2]) + day_window - now) / 1000)
  )
end

if retry_after > 0 then
  return {'limited', math.max(1, retry_after)}
end

redis.call('ZADD', KEYS[1], now, ARGV[5])
redis.call('PEXPIRE', KEYS[1], day_window)
return {'admitted', 0}
"""


@dataclass(frozen=True)
class LookupAdmissionDecision:
    allowed: bool
    retry_after_seconds: int | None = None


class LookupAdmission:
    """Applies the shared sliding-window limit to both account lookup APIs."""

    def __init__(
        self,
        redis: Redis,
        telemetry: Telemetry,
        per_minute_limit: int,
        per_day_limit: int,
    ) -> None:
        self._redis = redis
        self._telemetry = telemetry
        self._per_minute_limit = per_minute_limit
        self._per_day_limit = per_day_limit

    @classmethod
    def from_url(
        cls,
        url: str,
        telemetry: Telemetry,
        per_minute_limit: int,
        per_day_limit: int,
    ) -> "LookupAdmission":
        redis = Redis.from_url(
            url,
            decode_responses=True,
            socket_connect_timeout=1,
            socket_timeout=1,
            retry=Retry(NoBackoff(), 0),
        )
        return cls(redis, telemetry, per_minute_limit, per_day_limit)

    async def admit(self, user_id: str, operation: str) -> LookupAdmissionDecision:
        started = monotonic()
        outcome = "unavailable"
        try:
            result = await self._redis.eval(
                _ADMIT,
                1,
                _key(user_id),
                self._per_minute_limit,
                self._per_day_limit,
                MINUTE_MILLISECONDS,
                DAY_MILLISECONDS,
                uuid4().hex,
            )
            if not isinstance(result, list) or len(result) != 2:
                raise RedisError("Invalid lookup admission result")
            status, raw_retry_after = result
            try:
                retry_after = int(raw_retry_after)
            except TypeError, ValueError:
                raise RedisError("Invalid lookup admission result") from None
            if status == "admitted" and retry_after == 0:
                outcome = "accepted"
                return LookupAdmissionDecision(allowed=True)
            if status == "limited":
                if retry_after < 1:
                    raise RedisError("Invalid lookup admission retry interval")
                outcome = "denied"
                return LookupAdmissionDecision(
                    allowed=False,
                    retry_after_seconds=retry_after,
                )
            raise RedisError("Invalid lookup admission result")
        finally:
            elapsed = round((monotonic() - started) * 1000)
            self._telemetry.measure(
                "redis",
                elapsed,
                {"operation": operation, "outcome": outcome},
            )
            self._telemetry.event(
                "security", "lookup.request", outcome, operation=operation
            )

    async def close(self) -> None:
        try:
            await self._redis.aclose()
        except RedisError:
            pass


def _key(user_id: str) -> str:
    return f"member-lookup:admission:{{{user_id}}}"
