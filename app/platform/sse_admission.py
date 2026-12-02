"""Redis 기반 사용자별 SSE 입장 제한과 연결 lease."""

from dataclasses import dataclass

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from redis.exceptions import RedisError

CONCURRENT_STREAM_LIMIT = 3
TOKEN_BUCKET_CAPACITY = 5
TOKEN_REFILL_MILLISECONDS = 6_000
LEASE_TTL_MILLISECONDS = 60_000

_ADMIT = """
local time = redis.call('TIME')
local now = tonumber(time[1]) * 1000 + math.floor(tonumber(time[2]) / 1000)
local capacity = tonumber(ARGV[1])
local refill_ms = tonumber(ARGV[2])
local tokens = tonumber(redis.call('HGET', KEYS[1], 'tokens'))
local last = tonumber(redis.call('HGET', KEYS[1], 'updated_at'))
if tokens == nil then
  tokens = capacity
  last = now
else
  tokens = math.min(capacity, tokens + math.max(0, now - last) / refill_ms)
end
if tokens < 1 then
  redis.call('HSET', KEYS[1], 'tokens', tokens, 'updated_at', now)
  redis.call('PEXPIRE', KEYS[1], 60000)
  return {'rate_limit', math.max(1, math.ceil((1 - tokens) * refill_ms / 1000))}
end
tokens = tokens - 1
redis.call('HSET', KEYS[1], 'tokens', tokens, 'updated_at', now)
redis.call('PEXPIRE', KEYS[1], 60000)
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', now)
local count = redis.call('ZCARD', KEYS[2])
if count >= tonumber(ARGV[3]) then
  local first = redis.call('ZRANGE', KEYS[2], 0, 0, 'WITHSCORES')
  local retry_after = math.max(1, math.ceil((tonumber(first[2]) - now) / 1000))
  return {'connection_limit', retry_after}
end
redis.call('ZADD', KEYS[2], now + tonumber(ARGV[4]), ARGV[5])
redis.call('PEXPIRE', KEYS[2], tonumber(ARGV[4]))
return {'admitted', 0}
"""

_RENEW = """
local time = redis.call('TIME')
local now = tonumber(time[1]) * 1000 + math.floor(tonumber(time[2]) / 1000)
local score = redis.call('ZSCORE', KEYS[1], ARGV[1])
if not score or tonumber(score) <= now then
  redis.call('ZREM', KEYS[1], ARGV[1])
  return 0
end
local remaining = tonumber(ARGV[3])
if remaining <= 0 then
  redis.call('ZREM', KEYS[1], ARGV[1])
  return 0
end
local ttl = math.min(tonumber(ARGV[2]), remaining)
redis.call('ZADD', KEYS[1], now + ttl, ARGV[1])
local latest = redis.call('ZREVRANGE', KEYS[1], 0, 0, 'WITHSCORES')
redis.call('PEXPIREAT', KEYS[1], math.ceil(tonumber(latest[2])))
return 1
"""

_RELEASE = """
redis.call('ZREM', KEYS[1], ARGV[1])
if redis.call('ZCARD', KEYS[1]) == 0 then
  redis.call('DEL', KEYS[1])
end
return 1
"""


@dataclass(frozen=True)
class AdmissionDecision:
    admitted: bool
    error_code: str | None = None
    retry_after_seconds: int | None = None


class SseAdmission:
    """Coordinates stream admission across application instances."""

    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    @classmethod
    def from_url(cls, url: str) -> "SseAdmission":
        redis = Redis.from_url(
            url,
            decode_responses=True,
            socket_connect_timeout=1,
            socket_timeout=1,
            retry=Retry(NoBackoff(), 0),
        )
        return cls(redis)

    async def admit(self, user_id: str, lease_id: str) -> AdmissionDecision:
        token_key, lease_key = _keys(user_id)
        result = await self._redis.eval(
            _ADMIT,
            2,
            token_key,
            lease_key,
            TOKEN_BUCKET_CAPACITY,
            TOKEN_REFILL_MILLISECONDS,
            CONCURRENT_STREAM_LIMIT,
            LEASE_TTL_MILLISECONDS,
            lease_id,
        )
        outcome, retry_after = result
        if outcome == "admitted":
            return AdmissionDecision(admitted=True)
        if outcome not in {"rate_limit", "connection_limit"}:
            raise RedisError("Invalid SSE admission result")
        retry_after = int(retry_after)
        if retry_after < 1 or (outcome == "connection_limit" and retry_after > 60):
            raise RedisError("Invalid SSE admission retry interval")
        error_code = (
            "REQUEST_RATE_LIMIT" if outcome == "rate_limit" else "SSE_CONNECTION_LIMIT"
        )
        return AdmissionDecision(
            admitted=False,
            error_code=error_code,
            retry_after_seconds=retry_after,
        )

    async def renew(self, user_id: str, lease_id: str, remaining_ms: int) -> bool:
        _, lease_key = _keys(user_id)
        return bool(
            await self._redis.eval(
                _RENEW,
                1,
                lease_key,
                lease_id,
                LEASE_TTL_MILLISECONDS,
                remaining_ms,
            )
        )

    async def release(self, user_id: str, lease_id: str) -> None:
        _, lease_key = _keys(user_id)
        await self._redis.eval(_RELEASE, 1, lease_key, lease_id)

    async def close(self) -> None:
        await self._redis.aclose()


def _keys(user_id: str) -> tuple[str, str]:
    namespace = f"sse:admission:{{{user_id}}}"
    return f"{namespace}:tokens", f"{namespace}:leases"
