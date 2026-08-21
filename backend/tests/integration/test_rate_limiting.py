"""The sliding-window rate limiter against a real Redis.

Needs no PostgreSQL: what is under test is the Lua script, whose entire purpose
is to make trim-count-add atomic *on the server*. A Python fake would have to
reimplement that atomicity and would then be asserting its own behaviour.

The property that matters most is the concurrency one. Executed as separate
commands, two simultaneous requests can both observe N-1 entries and both insert,
letting a limit of N admit N+1. A pipeline does not fix that either — pipelining
is not mutual exclusion. Lua is, and
``test_concurrent_requests_cannot_exceed_the_limit`` is the proof.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest

from app.core.config import RateLimitPolicy, Settings
from app.core.exceptions import RateLimitExceededError
from app.services.rate_limiter import RateLimiter
from tests.conftest import TEST_REDIS_URL, requires_redis

pytestmark = [requires_redis, pytest.mark.integration]


@pytest.fixture
async def redis_client():  # noqa: ANN201
    import redis.asyncio as redis_asyncio

    client = redis_asyncio.Redis.from_url(TEST_REDIS_URL, decode_responses=True)
    yield client
    await client.aclose()


@pytest.fixture
def limiter(redis_client) -> RateLimiter:  # noqa: ANN001
    settings = Settings(JWT_SECRET="x" * 40, RATE_LIMIT_ENABLED=True)
    return RateLimiter(redis_client, settings)


@pytest.fixture
def identity() -> str:
    """A fresh key per test, so no test inherits another window."""
    return f"test-{uuid.uuid4().hex}"


class TestBasicEnforcement:
    async def test_allows_up_to_the_limit_then_rejects(
        self, limiter: RateLimiter, identity: str
    ) -> None:
        policy = RateLimitPolicy(limit=5, window_seconds=60)

        for attempt in range(5):
            result = await limiter.check("login", identity, policy)
            assert result.allowed is True, f"attempt {attempt + 1} should be allowed"

        blocked = await limiter.check("login", identity, policy)
        assert blocked.allowed is False

    async def test_remaining_counts_down(
        self, limiter: RateLimiter, identity: str
    ) -> None:
        policy = RateLimitPolicy(limit=3, window_seconds=60)
        remaining = [
            (await limiter.check("api", identity, policy)).remaining for _ in range(3)
        ]
        assert remaining == [2, 1, 0]

    async def test_retry_after_is_positive_when_blocked(
        self, limiter: RateLimiter, identity: str
    ) -> None:
        """Derived from the oldest surviving entry, so a client retry is not
        wasted — it points at the moment a slot actually frees up.
        """
        policy = RateLimitPolicy(limit=1, window_seconds=60)
        await limiter.check("api", identity, policy)
        blocked = await limiter.check("api", identity, policy)
        assert blocked.allowed is False
        assert 0 < blocked.retry_after_seconds <= 60

    async def test_buckets_are_independent(
        self, limiter: RateLimiter, identity: str
    ) -> None:
        """Exhausting the export budget must not lock the caller out of login."""
        policy = RateLimitPolicy(limit=1, window_seconds=60)
        await limiter.check("export", identity, policy)
        assert (await limiter.check("export", identity, policy)).allowed is False
        assert (await limiter.check("login", identity, policy)).allowed is True

    async def test_identities_are_independent(self, limiter: RateLimiter) -> None:
        """Per-user keying: one busy user must not throttle everyone else."""
        policy = RateLimitPolicy(limit=1, window_seconds=60)
        first, second = f"u-{uuid.uuid4().hex}", f"u-{uuid.uuid4().hex}"
        await limiter.check("api", first, policy)
        assert (await limiter.check("api", first, policy)).allowed is False
        assert (await limiter.check("api", second, policy)).allowed is True

    async def test_enforce_raises_with_a_retry_after(
        self, limiter: RateLimiter, identity: str
    ) -> None:
        policy = RateLimitPolicy(limit=1, window_seconds=60)
        await limiter.enforce("api", identity, policy)
        with pytest.raises(RateLimitExceededError) as exc_info:
            await limiter.enforce("api", identity, policy)
        assert exc_info.value.status_code == 429
        assert exc_info.value.retry_after_seconds > 0
        assert exc_info.value.details["limit"] == 1


class TestAtomicity:
    async def test_concurrent_requests_cannot_exceed_the_limit(
        self, limiter: RateLimiter, identity: str
    ) -> None:
        """The reason the window is a Lua script rather than separate commands.

        Fifty simultaneous attempts against a limit of 10 must yield exactly 10
        allowances. A non-atomic implementation overshoots here, and overshoots by
        more as concurrency rises — precisely when a rate limit matters.
        """
        policy = RateLimitPolicy(limit=10, window_seconds=60)

        results = await asyncio.gather(
            *(limiter.check("login", identity, policy) for _ in range(50))
        )

        allowed = sum(1 for r in results if r.allowed)
        assert allowed == 10, f"expected exactly 10 allowed, got {allowed}"

    async def test_same_millisecond_requests_are_counted_separately(
        self, limiter: RateLimiter, identity: str
    ) -> None:
        """The sorted set is scored by timestamp, so two requests in the same
        millisecond would collapse into one entry without the unique member
        suffix — silently doubling the effective limit under load.
        """
        policy = RateLimitPolicy(limit=3, window_seconds=60)
        results = await asyncio.gather(
            *(limiter.check("api", identity, policy) for _ in range(6))
        )
        assert sum(1 for r in results if r.allowed) == 3


class TestWindowBehaviour:
    async def test_the_window_slides(self, limiter: RateLimiter, identity: str) -> None:
        """A 1-second window keeps this testable without a slow sleep.

        The boundary-burst weakness of a fixed window is what this design avoids:
        with a fixed window a client could send the full budget at 11:59:59 and
        the full budget again at 12:00:00.
        """
        policy = RateLimitPolicy(limit=2, window_seconds=1)

        assert (await limiter.check("api", identity, policy)).allowed is True
        assert (await limiter.check("api", identity, policy)).allowed is True
        assert (await limiter.check("api", identity, policy)).allowed is False

        await asyncio.sleep(1.1)

        assert (await limiter.check("api", identity, policy)).allowed is True

    async def test_cost_consumes_several_slots(
        self, limiter: RateLimiter, identity: str
    ) -> None:
        """Lets one expensive endpoint draw more from a shared budget without
        inventing a second bucket for every variation.
        """
        policy = RateLimitPolicy(limit=10, window_seconds=60)
        result = await limiter.check("export", identity, policy, cost=4)
        assert result.allowed is True
        assert result.remaining == 6

    async def test_the_key_expires_so_idle_identities_are_not_retained(
        self, limiter: RateLimiter, redis_client, identity: str
    ) -> None:
        """PEXPIRE on every write. Without it Redis accumulates one sorted set
        per identity forever — a slow leak proportional to unique users and IPs.
        """
        policy = RateLimitPolicy(limit=5, window_seconds=60)
        await limiter.check("api", identity, policy)

        ttl = await redis_client.pttl(f"ratelimit:api:{identity}")
        assert 0 < ttl <= 60_000


class TestReset:
    async def test_reset_clears_the_bucket(
        self, limiter: RateLimiter, identity: str
    ) -> None:
        """Called after a successful login.

        The limit exists to throttle guessing; a correct password proves the
        caller is not guessing, and leaving the counter would lock out a user who
        mistyped four times and then got it right.
        """
        policy = RateLimitPolicy(limit=2, window_seconds=60)
        await limiter.check("login", identity, policy)
        await limiter.check("login", identity, policy)
        assert (await limiter.check("login", identity, policy)).allowed is False

        await limiter.reset("login", identity)

        assert (await limiter.check("login", identity, policy)).allowed is True

    async def test_reset_only_affects_the_named_bucket(
        self, limiter: RateLimiter, identity: str
    ) -> None:
        policy = RateLimitPolicy(limit=1, window_seconds=60)
        await limiter.check("login", identity, policy)
        await limiter.check("export", identity, policy)

        await limiter.reset("login", identity)

        assert (await limiter.check("login", identity, policy)).allowed is True
        assert (await limiter.check("export", identity, policy)).allowed is False
