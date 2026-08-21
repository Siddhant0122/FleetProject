"""Fixtures for the suites that need real PostgreSQL and Redis.

Schema setup runs **Alembic**, not ``Base.metadata.create_all()``. That is
deliberate and load-bearing: the invariants these suites exist to prove — the
partial unique index on RUNNING trips, the partial unique index on open deviation
episodes, the functional index on ``lower(email)`` — are expressed only in the
migration. ``create_all`` cannot emit them, so a suite built on it would happily
pass while the real deployed schema lacked the constraint. Running the migration
also means the migration itself is exercised on every test run.

Isolation between tests is by TRUNCATE, not by wrapping each test in a
transaction that is rolled back. The transaction trick is faster but it makes
concurrency tests impossible: two "concurrent" sessions inside one outer
transaction cannot see each other, which is precisely the interaction under
test. Fixture correctness beats fixture speed here.
"""

from __future__ import annotations

import os
import uuid
from typing import AsyncIterator

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import Settings
from app.core.security import BcryptPasswordHasher
from app.domain.routes.geometry import RouteGeometry
from app.domain.users.roles import Role
from app.models.organization import Organization
from app.models.planned_route import PlannedRoute
from app.models.user import User
from app.models.vehicle import Vehicle
from tests.conftest import TEST_DATABASE_URL, TEST_REDIS_URL

#: Truncated between tests, children first so FKs never block.
_TABLES = [
    "alerts",
    "telemetry_readings",
    "route_deviations",
    "trips",
    "planned_routes",
    "vehicles",
    "users",
    "organizations",
]


@pytest.fixture(scope="session")
def integration_settings() -> Settings:
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL is not set")
    return Settings(
        ENVIRONMENT="development",
        DATABASE_URL=TEST_DATABASE_URL,
        REDIS_URL=TEST_REDIS_URL,
        JWT_SECRET="integration-test-secret-at-least-32-characters-long",
        LOG_LEVEL="WARNING",
        LOG_JSON=False,
        EMAIL_PROVIDER="mock",
        MQTT_TOPIC_PREFIX="fleet-integration-test",
        DEVIATION_THRESHOLD_METERS=150.0,
        DEVIATION_CLEAR_HYSTERESIS_METERS=100.0,
        VEHICLE_OFFLINE_THRESHOLD_SECONDS=60,
        # Off for most tests; the rate-limit suite builds its own Settings with
        # real limits. Otherwise a 100-request test would trip the API budget and
        # fail for the wrong reason.
        RATE_LIMIT_ENABLED=False,
    )


def _run_migrations(settings: Settings) -> None:
    """Apply the real migration chain to the test database.

    ``downgrade base`` runs first so a schema left over from a previous run
    (possibly from an older revision) cannot make results depend on run order.
    """
    from alembic import command
    from alembic.config import Config

    # SAFETY GUARD. This function runs `alembic downgrade base`, which DROPS
    # EVERY TABLE. If the resolved URL ever pointed at a development database —
    # a stale settings cache, a mistyped export, an inherited DATABASE_URL — it
    # would silently destroy real data. Requiring the database name to end in
    # "_test" makes that mistake impossible rather than merely unlikely.
    database_name = str(settings.DATABASE_URL).rsplit("/", 1)[-1].split("?")[0]
    if not database_name.endswith("_test"):
        raise RuntimeError(
            f"refusing to run destructive test migrations against database "
            f"{database_name!r}: the test database name must end in '_test'. "
            f"Set TEST_DATABASE_URL to a dedicated database."
        )

    config = Config("alembic.ini")
    config.set_main_option("script_location", "migrations")
    # Not set_main_option: it goes through ConfigParser, which chokes on a
    # percent-encoded character in the password. env.py reads the URL from
    # Settings, and DATABASE_URL below is what Settings picks up.
    # migrations/env.py reads settings through app.core.config, so point that at
    # the test database too.
    os.environ["DATABASE_URL"] = str(settings.DATABASE_URL)
    command.downgrade(config, "base")
    command.upgrade(config, "head")


@pytest.fixture(scope="session")
def migrated_database(integration_settings: Settings) -> Settings:
    """Apply the migration chain once per test session.

    A **synchronous** fixture on purpose. Alembic is synchronous, so this needs
    no event loop — which is what lets it be session-scoped. The previous version
    combined migration and engine creation into one session-scoped *async*
    fixture, and that cannot work: pytest-asyncio gives each test a
    function-scoped event loop, so a session-scoped async fixture has no loop to
    live on and every dependent test errored at setup with a request for
    ``event_loop``.

    Splitting the two also means the expensive part (migrations) happens once
    while the cheap part (an engine handle) is per-test.
    """
    import sqlalchemy

    sync_url = integration_settings.alembic_url
    try:
        engine = sqlalchemy.create_engine(sync_url)
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        engine.dispose()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"cannot reach the test database: {exc}")

    _run_migrations(integration_settings)
    return integration_settings


@pytest_asyncio.fixture
async def db_engine(
    integration_settings: Settings, migrated_database: Settings
) -> AsyncIterator[AsyncEngine]:
    """A per-test async engine bound to the current event loop.

    Function-scoped because an asyncpg connection pool is tied to the loop that
    created it; reusing one across loops raises. Construction is lazy (no
    connection until first use), so the per-test cost is one connect.
    """
    engine = create_async_engine(
        integration_settings.sqlalchemy_url, pool_pre_ping=True
    )
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def db_session(
    db_engine: AsyncEngine, clean_database: None
) -> AsyncIterator[AsyncSession]:
    """A session for direct assertions. Committed work is visible to others."""
    factory = async_sessionmaker(bind=db_engine, expire_on_commit=False, autoflush=False)
    async with factory() as session:
        yield session


@pytest_asyncio.fixture
async def clean_database(db_engine: AsyncEngine) -> AsyncIterator[None]:
    """Empty every table before the test that asks for it.

    Deliberately NOT autouse. These fixtures are registered as a global
    plugin so all three database-backed suites can share them, and an
    autouse fixture that skips when TEST_DATABASE_URL is unset would skip
    the pure-unit suite as well. Instead ``db_session`` and
    ``session_factory`` depend on it, so any test that touches the database
    gets a clean one and no test pays for infrastructure it does not use.

    One ``TRUNCATE ... RESTART IDENTITY CASCADE`` is a single round trip and
    resets identity sequences, so ``telemetry_readings.id`` starts at 1 in every
    test and id assertions stay stable.
    """
    async with db_engine.begin() as connection:
        await connection.execute(
            text(f"TRUNCATE TABLE {', '.join(_TABLES)} RESTART IDENTITY CASCADE")
        )
    yield


@pytest_asyncio.fixture
async def session_factory(db_engine: AsyncEngine, clean_database: None):
    """Handed to concurrency tests so each task opens its own session — and
    therefore its own transaction, which is the whole point.
    """
    return async_sessionmaker(bind=db_engine, expire_on_commit=False, autoflush=False)


# --------------------------------------------------------------------------- #
# Seed helpers. Two tenants, because most of what these suites assert is that
# one cannot see the other.
# --------------------------------------------------------------------------- #
DEMO_ROUTE_POINTS = [
    (77.5946, 12.9716),
    (77.6100, 12.9800),
    (77.6300, 12.9900),
    (77.6500, 13.0000),
]

TEST_PASSWORD = "IntegrationTest123!"

#: Cost 4 rather than the production 12: these fixtures create users on every
#: test, and 250 ms each would dominate the suite runtime. The real cost factor
#: is asserted in tests/unit/test_security.py.
_hasher = BcryptPasswordHasher(rounds=4)


class Tenant:
    """Everything a test needs about one seeded organization."""

    def __init__(
        self,
        organization: Organization,
        admin: User,
        user: User,
        vehicles: list[Vehicle],
        route: PlannedRoute,
    ) -> None:
        self.organization = organization
        self.admin = admin
        self.user = user
        self.vehicles = vehicles
        self.route = route

    @property
    def id(self) -> uuid.UUID:
        return self.organization.id

    @property
    def vehicle(self) -> Vehicle:
        return self.vehicles[0]


async def seed_tenant(
    session: AsyncSession, slug: str, *, vehicle_count: int = 2
) -> Tenant:
    organization = Organization(
        name=f"{slug.title()} Logistics", slug=slug, contact_email=f"ops@{slug}.example.com"
    )
    session.add(organization)
    await session.flush()

    admin = User(
        organization_id=organization.id,
        email=f"admin@{slug}.example.com",
        password_hash=_hasher.hash(TEST_PASSWORD),
        full_name=f"{slug.title()} Admin",
        role=Role.ORG_ADMIN.value,
        receives_alerts=True,
    )
    user = User(
        organization_id=organization.id,
        email=f"user@{slug}.example.com",
        password_hash=_hasher.hash(TEST_PASSWORD),
        full_name=f"{slug.title()} User",
        role=Role.ORG_USER.value,
        receives_alerts=True,
    )
    session.add_all([admin, user])

    geometry = RouteGeometry.from_points(DEMO_ROUTE_POINTS)
    route = PlannedRoute(
        organization_id=organization.id,
        name=f"{slug.title()} Main Route",
        geometry=geometry.to_stored(),
        point_count=len(geometry.points),
        total_length_meters=geometry.total_length_meters,
        bbox=geometry.bounding_box.to_dict(),
    )
    session.add(route)

    vehicles = [
        Vehicle(
            organization_id=organization.id,
            device_code=f"{slug[:2].upper()}-TRK-{index + 1:03d}",
            name=f"{slug.title()} Truck {index + 1}",
        )
        for index in range(vehicle_count)
    ]
    session.add_all(vehicles)

    await session.flush()
    await session.commit()
    return Tenant(organization, admin, user, vehicles, route)


async def seed_super_admin(session: AsyncSession) -> User:
    admin = User(
        organization_id=None,
        email="root@platform.example.com",
        password_hash=_hasher.hash(TEST_PASSWORD),
        full_name="Platform Administrator",
        role=Role.SUPER_ADMIN.value,
        receives_alerts=False,
    )
    session.add(admin)
    await session.commit()
    return admin


@pytest_asyncio.fixture
async def tenant_a(db_session: AsyncSession) -> Tenant:
    return await seed_tenant(db_session, "northwind")


@pytest_asyncio.fixture
async def tenant_b(db_session: AsyncSession) -> Tenant:
    return await seed_tenant(db_session, "meridian")


@pytest_asyncio.fixture
async def platform_admin(db_session: AsyncSession) -> User:
    return await seed_super_admin(db_session)


# --------------------------------------------------------------------------- #
# HTTP client
#
# The security suite asserts over real HTTP rather than by calling services
# directly, because that is where the authorization dependencies actually run.
# A service-level test cannot catch a route that forgot to declare a scope
# dependency, and that omission is exactly the tenant-isolation bug worth
# guarding against.
# --------------------------------------------------------------------------- #
@pytest_asyncio.fixture
async def api_app(db_engine: AsyncEngine, integration_settings: Settings, clean_database: None):  # noqa: ANN201
    """A real application instance wired to the test database and Redis.

    Only two things are overridden:

    * ``get_db`` — to bind to the test engine while preserving the
      commit-on-success / rollback-on-error semantics the production dependency
      has. Overriding it with a plain session would silently disable the
      transaction boundary these tests rely on.
    * the lifespan is skipped, so no MQTT consumer or email worker starts. The
      tests drive ingestion directly through ``TelemetryService``, which is the
      same code the worker calls.
    """
    import redis.asyncio as redis_asyncio

    from app.api.dependencies import get_db
    from app.core.config import get_settings
    from app.core.database import init_engine
    from app.main import create_app
    from app.services.deviation_service import RouteGeometryCache
    from app.services.email.service import EmailQueue
    from app.services.idempotency import IdempotencyStore
    from app.services.live_bus import LiveEventBus
    from app.services.rate_limiter import RateLimiter
    from app.websocket.manager import ConnectionManager

    get_settings.cache_clear()
    init_engine(integration_settings)

    app = create_app(integration_settings)

    redis_client = redis_asyncio.Redis.from_url(
        str(integration_settings.REDIS_URL), decode_responses=True
    )
    app.state.redis = redis_client
    app.state.rate_limiter = RateLimiter(redis_client, integration_settings)
    app.state.live_bus = LiveEventBus(redis_client)
    app.state.email_queue = EmailQueue(redis_client)
    app.state.idempotency_store = IdempotencyStore(redis_client)
    app.state.geometry_cache = RouteGeometryCache()
    app.state.connection_manager = ConnectionManager(app.state.live_bus)
    app.state.mqtt_consumer = None
    app.state.email_worker = None

    factory = async_sessionmaker(bind=db_engine, expire_on_commit=False, autoflush=False)

    async def _override_get_db():
        session = factory()
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()

    app.dependency_overrides[get_db] = _override_get_db

    try:
        yield app
    finally:
        app.dependency_overrides.clear()
        await redis_client.aclose()


@pytest_asyncio.fixture
async def client(api_app) -> AsyncIterator:  # noqa: ANN001
    """Unauthenticated HTTP client speaking to the app in-process."""
    import httpx

    transport = httpx.ASGITransport(app=api_app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http_client:
        yield http_client


async def login(http_client, email: str, password: str = TEST_PASSWORD) -> str:  # noqa: ANN001
    """Obtain a real access token through the real login endpoint.

    Tests authenticate the way a user does rather than minting tokens directly,
    so the login path, the password hash and the claim construction are all
    covered incidentally by every authenticated test.
    """
    response = await http_client.post(
        "/api/v1/auth/login", json={"email": email, "password": password}
    )
    assert response.status_code == 200, response.text
    return response.json()["access_token"]


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}
