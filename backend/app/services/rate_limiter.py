"""Redis-backed rate limiting.

Fixed window vs sliding window — and what we chose
--------------------------------------------------
**Fixed window** (``INCR`` a key named for the current minute, expire it) is one
round trip and O(1) memory.  Its flaw is the boundary burst: with a 5/minute
limit, a client can send 5 requests at 11:59:59 and 5 more at 12:00:00 — ten
requests in one second, all "within limit".  For a login endpoint that is a
2x weakening of exactly the control that matters.

**Sliding window log** (a sorted set of request timestamps; drop entries older
than the window, then count) has no boundary artefact: the limit holds over
*every* window position.  It costs O(limit) memory per key, which is fine
because the limits here are tens of requests, not millions.

We use the sliding window log. The implementation is a single Lua script so the
trim-count-add sequence is **atomic on the server**: done as separate commands,
two concurrent requests can both count N-1 and both insert, letting a limit of N
admit N+1. A ``MULTI``/pipeline would not fix that either — pipelining is not
mutual exclusion. Lua is, and it also collapses the whole operation into one
round trip.

Why Redis rather than in-process counters
-----------------------------------------
Per-process counters multiply the effective limit by the replica count, and they
reset on every deploy. Neither is acceptable for a login throttle. Redis is the
shared state that makes "5 per minute" mean the same thing at 1 replica and at
20.

What happens when Redis is unavailable
--------------------------------------
Configurable, because the right answer is a business decision rather than a
technical one:

* ``fail_open`` (default) — allow the request, log a warning at ERROR level,
  increment a counter.  Chosen as the default because a Redis outage otherwise
  takes down the entire API, converting a degraded security control into a total
  outage.  The exposure is bounded: the login endpoint still hashes with bcrypt
  (~250 ms), auth still applies, and the outage is loud.
* ``fail_closed`` — reject with 503.  Correct for a deployment where brute-force
  resistance is a compliance requirement and unavailability is preferable to an
  unthrottled login endpoint.

Deliberately *not* rate-limited by this class: MQTT telemetry ingestion.  A
fleet of 100 000 devices publishing every 2 seconds is normal traffic, not
abuse, and applying an API-shaped per-user limit to it would drop legitimate
telemetry.  Ingestion is protected instead by the bounded hand-off queue in
``workers/mqtt_consumer.py``, which is backpressure rather than rejection.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from redis.asyncio.client import Redis
from redis.exceptions import RedisError

from app.core.config import RateLimitPolicy, Settings, get_settings
from app.core.exceptions import RateLimitExceededError, ServiceUnavailableError
from app.core.logging import get_logger
from app.core.redis import RedisKeys

logger = get_logger(__name__)

# KEYS[1] = the sliding-window key
# ARGV[1] = now (ms), ARGV[2] = window (ms), ARGV[3] = limit, ARGV[4] = member
# Returns { allowed (0|1), current_count, retry_after_ms }
_SLIDING_WINDOW_LUA = """
local key    = KEYS[1]
local now    = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local limit  = tonumber(ARGV[3])
local member = ARGV[4]

-- Drop everything that has aged out of the window.
redis.call('ZREMRANGEBYSCORE', key, 0, now - window)

local count = redis.call('ZCARD', key)
if count >= limit then
    -- Retry-After is derived from the OLDEST surviving entry: that is the
    -- moment a slot actually frees up, so the client's retry is not wasted.
    local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
    local retry_after = window
    if oldest[2] then
        retry_after = (tonumber(oldest[2]) + window) - now
        if retry_after < 0 then retry_after = 0 end
    end
    return {0, count, retry_after}
end

redis.call('ZADD', key, now, member)
-- Expire the whole key one window after the newest entry, so idle identities
-- do not accumulate in Redis forever.  Cheaper and more robust than a sweeper.
redis.call('PEXPIRE', key, window)
return {1, count + 1, 0}
"""


@dataclass(frozen=True, slots=True)
class RateLimitResult:
    allowed: bool
    limit: int
    remaining: int
    retry_after_seconds: int
    degraded: bool = False
    """True when Redis was unavailable and the fail mode decided the outcome."""


class RateLimiter:
    def __init__(self, redis: Redis, settings: Settings | None = None) -> None:
        self._redis = redis
        self._settings = settings or get_settings()
        self._script = None  # registered lazily; survives Redis reconnects

    async def check(
        self,
        bucket: str,
        identity: str,
        policy: RateLimitPolicy,
        *,
        cost: int = 1,
    ) -> RateLimitResult:
        """Consume one slot.  Returns the outcome; never raises for "over limit".

        ``cost`` lets an expensive endpoint consume several slots from the same
        budget (an export could count as 5), so one policy can express "either
        100 cheap calls or 20 expensive ones" without a second bucket.
        """
        if not self._settings.RATE_LIMIT_ENABLED:
            return RateLimitResult(True, policy.limit, policy.limit, 0)

        key = RedisKeys.rate_limit(bucket, identity)
        now_ms = int(time.time() * 1000)
        window_ms = policy.window_seconds * 1000

        try:
            if self._script is None:
                self._script = self._redis.register_script(_SLIDING_WINDOW_LUA)
            allowed = True
            count = 0
            retry_after_ms = 0
            for i in range(cost):
                # A unique member per slot; the counter suffix prevents two
                # requests in the same millisecond from collapsing into one ZSET
                # entry (which would silently double the effective limit).
                member = f"{now_ms}-{identity}-{i}-{time.perf_counter_ns()}"
                raw = await self._script(
                    keys=[key],
                    args=[now_ms, window_ms, policy.limit, member],
                )
                allowed = bool(int(raw[0]))
                count = int(raw[1])
                retry_after_ms = int(raw[2])
                if not allowed:
                    break

            return RateLimitResult(
                allowed=allowed,
                limit=policy.limit,
                remaining=max(0, policy.limit - count),
                retry_after_seconds=max(1, (retry_after_ms + 999) // 1000)
                if not allowed
                else 0,
            )

        except RedisError as exc:
            return self._handle_degraded(bucket, identity, policy, exc)

    async def enforce(
        self,
        bucket: str,
        identity: str,
        policy: RateLimitPolicy,
        *,
        cost: int = 1,
    ) -> RateLimitResult:
        """``check`` but raises ``RateLimitExceededError`` when over limit."""
        result = await self.check(bucket, identity, policy, cost=cost)
        if not result.allowed:
            logger.warning(
                "rate limit exceeded",
                extra={
                    "rate_limit_bucket": bucket,
                    "rate_limit_identity": identity,
                    "rate_limit_policy": str(policy),
                },
            )
            raise RateLimitExceededError(
                f"Rate limit exceeded for {bucket}. Retry in "
                f"{result.retry_after_seconds}s.",
                retry_after_seconds=result.retry_after_seconds,
                details={"limit": policy.limit, "window_seconds": policy.window_seconds},
            )
        return result

    async def reset(self, bucket: str, identity: str) -> None:
        """Clear a bucket.

        Called after a *successful* login: the point of the login limit is to
        throttle guessing, and a correct password proves the caller is not
        guessing.  Leaving the counter would lock out a user who mistyped four
        times and then got it right.
        """
        try:
            await self._redis.delete(RedisKeys.rate_limit(bucket, identity))
        except RedisError as exc:  # non-fatal by definition
            logger.warning("rate limit reset failed", extra={"error": str(exc)})

    # ------------------------------------------------------------------ #
    def _handle_degraded(
        self,
        bucket: str,
        identity: str,
        policy: RateLimitPolicy,
        exc: Exception,
    ) -> RateLimitResult:
        fail_open = self._settings.RATE_LIMIT_FAIL_MODE == "fail_open"
        logger.error(
            "rate limiter degraded: redis unavailable",
            extra={
                "rate_limit_bucket": bucket,
                "rate_limit_fail_mode": self._settings.RATE_LIMIT_FAIL_MODE,
                "error": str(exc),
            },
        )
        if not fail_open:
            raise ServiceUnavailableError(
                "Rate limiting is unavailable; request rejected."
            ) from exc
        return RateLimitResult(
            allowed=True,
            limit=policy.limit,
            remaining=policy.limit,
            retry_after_seconds=0,
            degraded=True,
        )
