"""Database engine, session factory and the Unit-of-Work boundary.

Transaction boundary policy (the important part)
-----------------------------------------------
**One HTTP request == one database transaction.**  The boundary is owned by the
dependency/context-manager in this module, *not* by services or repositories:

* repositories only ``add``/``flush``/``select`` — they never commit, so they
  compose freely inside a larger transaction;
* services express business invariants (locks, checks, writes) and assume they
  run inside a transaction;
* the outermost caller (an HTTP dependency, an MQTT processor, a worker tick)
  decides when to commit.

If a service could commit on its own, a route that performs two service calls
could leave the database half-updated when the second one fails.  Centralising
the boundary makes "all or nothing" structural rather than a thing every author
has to remember.

Isolation level: PostgreSQL's default ``READ COMMITTED``.  We do **not** rely on
`SERIALIZABLE` for the one-active-trip-per-vehicle invariant, because that
invariant is enforced by a partial unique index plus a row lock (see
``services/trip_service.py``) — a database guarantee that holds regardless of
isolation level, retry logic, or how many API replicas are running.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import AsyncIterator

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from app.core.config import Settings, get_settings
from app.core.logging import get_logger

logger = get_logger(__name__)


class Base(DeclarativeBase):
    """Declarative base for all ORM models."""


_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def create_engine(settings: Settings | None = None) -> AsyncEngine:
    settings = settings or get_settings()
    return create_async_engine(
        settings.sqlalchemy_url,
        echo=settings.DB_ECHO,
        # Pool sizing: every API replica holds up to
        # (DB_POOL_SIZE + DB_MAX_OVERFLOW) connections.  PostgreSQL's
        # max_connections is the real budget, so this must be
        # `replicas * (pool + overflow) + workers < max_connections`.
        # See README "database connection pooling" for the 10x/100x plan
        # (answer: PgBouncer in transaction mode, not a bigger pool).
        pool_size=settings.DB_POOL_SIZE,
        max_overflow=settings.DB_MAX_OVERFLOW,
        pool_timeout=settings.DB_POOL_TIMEOUT_SECONDS,
        # Recycle before typical cloud load-balancer idle timeouts, and verify
        # liveness on checkout so a failed-over primary surfaces as a clean
        # retry instead of a mid-transaction crash.
        pool_recycle=1800,
        pool_pre_ping=True,
    )


def init_engine(settings: Settings | None = None) -> AsyncEngine:
    """Create the process-wide engine.  Called once from the app lifespan."""
    global _engine, _session_factory
    if _engine is None:
        _engine = create_engine(settings)
        _session_factory = async_sessionmaker(
            bind=_engine,
            expire_on_commit=False,  # response serialisation happens post-commit
            autoflush=False,  # flushes must be explicit and visible in services
        )
        logger.info("database engine initialised")
    return _engine


def get_engine() -> AsyncEngine:
    if _engine is None:
        raise RuntimeError("database engine not initialised; call init_engine() first")
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    if _session_factory is None:
        init_engine()
    assert _session_factory is not None
    return _session_factory


async def dispose_engine() -> None:
    global _engine, _session_factory
    if _engine is not None:
        await _engine.dispose()
        _engine = None
        _session_factory = None
        logger.info("database engine disposed")


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    """Unit of work: commit on clean exit, roll back on any exception.

    Used by workers and scripts.  HTTP requests go through
    ``api.dependencies.get_db`` which wraps this same guarantee.
    """
    factory = get_session_factory()
    session = factory()
    try:
        yield session
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    finally:
        await session.close()
