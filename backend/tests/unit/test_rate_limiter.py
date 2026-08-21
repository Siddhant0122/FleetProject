"""Rate-limit policy parsing and the Redis-unavailable behaviour.

The sliding-window algorithm itself is a Lua script and is therefore tested
against a real Redis in ``tests/integration/test_rate_limiting.py`` — its whole
point is server-side atomicity, which a Python fake cannot demonstrate. What is
unit-testable, and tested here, is the configuration surface and the degradation
policy: what happens to traffic when Redis is gone.
"""

from __future__ import annotations

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from app.core.config import RateLimitPolicy, Settings
from app.core.exceptions import ServiceUnavailableError
from app.services.rate_limiter import RateLimiter


class BrokenRedis:
    """Every call fails, as it would during a Redis outage."""

    def __init__(self) -> None:
        self.calls = 0

    def register_script(self, _script: str):  # noqa: ANN202
        async def _run(*_args, **_kwargs):
            self.calls += 1
            raise RedisConnectionError("connection refused")

        return _run

    async def delete(self, *_keys: str) -> int:
        raise RedisConnectionError("connection refused")


class TestPolicyParsing:
    @pytest.mark.parametrize(
        ("spec", "limit", "window"),
        [
            ("5/60", 5, 60),
            ("100/60", 100, 60),
            ("10/300", 10, 300),
            (" 20 / 90 ", 20, 90),  # tolerant of whitespace in .env files
            ("1/1", 1, 1),
        ],
    )
    def test_valid_specs(self, spec: str, limit: int, window: int) -> None:
        policy = RateLimitPolicy.parse(spec)
        assert (policy.limit, policy.window_seconds) == (limit, window)

    @pytest.mark.parametrize(
        "spec", ["", "abc", "5", "5/", "/60", "5/0", "0/60", "-5/60", "5/60/2", "5.5/60"]
    )
    def test_malformed_specs_are_rejected(self, spec: str) -> None:
        """Rejected at parse time, which means at *boot* time.

        A typo in RATE_LIMIT_LOGIN must stop the process starting, not silently
        disable the login throttle.
        """
        with pytest.raises(ValueError):
            RateLimitPolicy.parse(spec)

    def test_str_is_human_readable(self) -> None:
        assert str(RateLimitPolicy.parse("5/60")) == "5/60s"

    def test_policy_is_hashable_and_immutable(self) -> None:
        policy = RateLimitPolicy.parse("5/60")
        assert {policy}  # usable as a dict key / in a set
        with pytest.raises((AttributeError, TypeError)):
            policy.limit = 99  # type: ignore[misc]


class TestSettingsValidateEveryPolicy:
    def test_a_bad_spec_prevents_boot(self) -> None:
        """Fail fast, loudly, at startup."""
        with pytest.raises(ValueError):
            Settings(
                JWT_SECRET="x" * 40,
                RATE_LIMIT_LOGIN="not-a-spec",
            )

    def test_all_policies_are_exposed_as_parsed_objects(self) -> None:
        settings = Settings(
            JWT_SECRET="x" * 40,
            RATE_LIMIT_LOGIN="5/60",
            RATE_LIMIT_API="100/60",
            RATE_LIMIT_WRITE="30/60",
            RATE_LIMIT_EXPORT="10/60",
            RATE_LIMIT_UPLOAD="10/300",
            RATE_LIMIT_WEBSOCKET="20/60",
        )
        assert settings.rate_limit_login.limit == 5
        assert settings.rate_limit_api.limit == 100
        assert settings.rate_limit_write.limit == 30
        assert settings.rate_limit_export.limit == 10
        assert settings.rate_limit_upload.window_seconds == 300
        assert settings.rate_limit_websocket.limit == 20


class TestRedisUnavailable:
    """What happens when Redis is gone is a business decision, so it is
    configurable — and both branches are tested because both will be used.
    """

    async def test_fail_open_allows_traffic_and_flags_degradation(self) -> None:
        """The default.

        A Redis outage otherwise takes down the entire API, converting a degraded
        security control into a total outage. The exposure is bounded: login still
        pays the bcrypt cost, authentication still applies, and the failure is
        logged at ERROR.
        """
        settings = Settings(JWT_SECRET="x" * 40, RATE_LIMIT_FAIL_MODE="fail_open")
        limiter = RateLimiter(BrokenRedis(), settings)  # type: ignore[arg-type]

        result = await limiter.check("login", "1.2.3.4", settings.rate_limit_login)

        assert result.allowed is True
        assert result.degraded is True
        # A degraded result must not claim a real remaining budget.
        assert result.remaining == settings.rate_limit_login.limit

    async def test_fail_closed_rejects_with_503(self) -> None:
        """For a deployment where brute-force resistance is a compliance
        requirement and unavailability is preferable to an unthrottled login.
        """
        settings = Settings(JWT_SECRET="x" * 40, RATE_LIMIT_FAIL_MODE="fail_closed")
        limiter = RateLimiter(BrokenRedis(), settings)  # type: ignore[arg-type]

        with pytest.raises(ServiceUnavailableError):
            await limiter.check("login", "1.2.3.4", settings.rate_limit_login)

    async def test_enforce_propagates_the_fail_closed_error(self) -> None:
        settings = Settings(JWT_SECRET="x" * 40, RATE_LIMIT_FAIL_MODE="fail_closed")
        limiter = RateLimiter(BrokenRedis(), settings)  # type: ignore[arg-type]
        with pytest.raises(ServiceUnavailableError):
            await limiter.enforce("api", "user-1", settings.rate_limit_api)

    async def test_reset_never_raises(self) -> None:
        """Called after a successful login. If it threw on a Redis outage it
        would turn a *successful* authentication into a 500.
        """
        settings = Settings(JWT_SECRET="x" * 40)
        limiter = RateLimiter(BrokenRedis(), settings)  # type: ignore[arg-type]
        await limiter.reset("login", "1.2.3.4")  # must not raise


class TestDisabled:
    async def test_disabling_short_circuits_without_touching_redis(self) -> None:
        """RATE_LIMIT_ENABLED=false must not merely allow everything — it must
        make no Redis calls at all, so a test or a local run needs no Redis.
        """
        settings = Settings(JWT_SECRET="x" * 40, RATE_LIMIT_ENABLED=False)
        redis = BrokenRedis()
        limiter = RateLimiter(redis, settings)  # type: ignore[arg-type]

        result = await limiter.check("api", "user-1", settings.rate_limit_api)

        assert result.allowed is True
        assert result.degraded is False
        assert redis.calls == 0
