"""Shared test fixtures.

Two tiers of test, deliberately separated:

* ``tests/unit`` — no infrastructure at all.  Pure domain logic and services
  driven through fakes.  These run everywhere, in under a second, and are the
  ones that must never be skipped.
* ``tests/integration``, ``tests/security``, ``tests/concurrency`` — require a
  real PostgreSQL and Redis, because what they assert *is* the database
  behaviour: a partial unique index under concurrency, ``ON CONFLICT DO
  NOTHING``, ``SELECT ... FOR UPDATE``, JSONB, and a Lua-scripted sliding
  window.  Faking those would test the fake.

The DB-backed suites skip with an explicit reason when the services are absent,
rather than silently passing.  A skipped test that looks like a pass is worse
than no test.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from typing import AsyncIterator, Iterator

import pytest

from app.core.config import Settings, get_settings
from app.core.security import PasswordHasher
from app.domain.users.principal import Principal
from app.domain.users.roles import Role

TEST_JWT_SECRET = "unit-test-secret-value-that-is-at-least-32-chars-long"


# --------------------------------------------------------------------------- #
# Settings
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="session")
def test_settings() -> Settings:
    """Settings built explicitly, not read from a developer's ``.env``.

    Tests that depend on ambient environment are tests that pass on one machine
    and fail on another.  Every knob the assertions care about is pinned here.
    """
    return Settings(
        ENVIRONMENT="development",
        LOG_LEVEL="WARNING",
        LOG_JSON=False,
        JWT_SECRET=TEST_JWT_SECRET,
        JWT_ACCESS_TOKEN_TTL_MINUTES=60,
        DEVIATION_THRESHOLD_METERS=150.0,
        DEVIATION_CLEAR_HYSTERESIS_METERS=100.0,
        DEVIATION_ALERT_COOLDOWN_SECONDS=900,
        VEHICLE_OFFLINE_THRESHOLD_SECONDS=60,
        TELEMETRY_MAX_CLOCK_SKEW_SECONDS=300,
        TELEMETRY_MAX_AGE_SECONDS=3600,
        ROUTE_MAX_POINTS=20000,
        ROUTE_UPLOAD_MAX_BYTES=2 * 1024 * 1024,
        RATE_LIMIT_ENABLED=True,
        EMAIL_PROVIDER="mock",
        MQTT_TOPIC_PREFIX="fleet-test",
    )


@pytest.fixture(autouse=True)
def _clear_settings_cache() -> Iterator[None]:
    """Reset the settings singleton around every test.

    ``get_settings`` is ``lru_cache``d for the process.  Without clearing it, a
    test that constructs the app leaks its configuration into the next test.
    """
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


# --------------------------------------------------------------------------- #
# Fast password hashing
# --------------------------------------------------------------------------- #
class FakePasswordHasher(PasswordHasher):
    """Deterministic, instant hashing for tests.

    bcrypt at cost 12 is ~250 ms *by design*.  A suite that creates a few dozen
    users would spend most of its runtime proving that bcrypt is slow, which is
    already established.  The real hasher is exercised in
    ``tests/unit/test_security.py``, where the assertion is about the hashing
    itself.
    """

    def hash(self, plain_password: str) -> str:
        return f"faked::{plain_password}"

    def verify(self, plain_password: str, password_hash: str) -> bool:
        return password_hash == f"faked::{plain_password}"


@pytest.fixture
def fake_hasher() -> FakePasswordHasher:
    return FakePasswordHasher()


# --------------------------------------------------------------------------- #
# Principals
# --------------------------------------------------------------------------- #
@pytest.fixture
def org_a_id() -> uuid.UUID:
    return uuid.UUID("11111111-1111-4111-8111-111111111111")


@pytest.fixture
def org_b_id() -> uuid.UUID:
    return uuid.UUID("22222222-2222-4222-8222-222222222222")


@pytest.fixture
def org_a_user(org_a_id: uuid.UUID) -> Principal:
    return Principal(
        user_id=uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"),
        role=Role.ORG_USER,
        organization_id=org_a_id,
        email="user@a.test",
    )


@pytest.fixture
def org_a_admin(org_a_id: uuid.UUID) -> Principal:
    return Principal(
        user_id=uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaab"),
        role=Role.ORG_ADMIN,
        organization_id=org_a_id,
        email="admin@a.test",
    )


@pytest.fixture
def org_b_user(org_b_id: uuid.UUID) -> Principal:
    return Principal(
        user_id=uuid.UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"),
        role=Role.ORG_USER,
        organization_id=org_b_id,
        email="user@b.test",
    )


@pytest.fixture
def super_admin() -> Principal:
    return Principal(
        user_id=uuid.UUID("55555555-5555-4555-8555-555555555555"),
        role=Role.SUPER_ADMIN,
        organization_id=None,
        email="root@platform.test",
    )


# --------------------------------------------------------------------------- #
# Infrastructure availability (for the DB-backed suites)
# --------------------------------------------------------------------------- #
TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
TEST_REDIS_URL = os.getenv("TEST_REDIS_URL", "redis://localhost:6379/15")

requires_postgres = pytest.mark.skipif(
    not TEST_DATABASE_URL,
    reason=(
        "TEST_DATABASE_URL is not set. These tests assert real PostgreSQL "
        "behaviour (partial unique indexes under concurrency, ON CONFLICT, "
        "SELECT FOR UPDATE) and cannot be meaningfully faked. Run "
        "`docker compose up -d postgres redis` and export "
        "TEST_DATABASE_URL=postgresql+asyncpg://fleet:fleet@localhost:5432/fleet_test"
    ),
)


async def _redis_available() -> bool:
    try:
        import redis.asyncio as redis

        client = redis.Redis.from_url(TEST_REDIS_URL, socket_connect_timeout=1)
        try:
            return bool(await client.ping())
        finally:
            await client.aclose()
    except Exception:  # noqa: BLE001
        return False


def _redis_reachable() -> bool:
    try:
        return asyncio.run(_redis_available())
    except Exception:  # noqa: BLE001
        return False


requires_redis = pytest.mark.skipif(
    not _redis_reachable(),
    reason=(
        f"Redis is not reachable at {TEST_REDIS_URL}. These tests assert real "
        "Redis semantics (atomic Lua sliding window, SET NX, streams with "
        "consumer groups). Run `docker compose up -d redis`."
    ),
)
