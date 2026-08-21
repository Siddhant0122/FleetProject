"""Redis connection management and channel/key naming.

Redis carries four *distinct* responsibilities here.  They are listed together
so the naming stays collision-free and so the failure impact of each is explicit
— that matters because they have very different tolerance for data loss.

===========================  ==================  ==============================
Responsibility               Primitive           If Redis dies
===========================  ==================  ==============================
Live telemetry fan-out       Pub/Sub             live map stops updating;
                                                 ingestion + persistence
                                                 continue (history intact)
Alert email queue            Stream + group      emails pause, then resume;
                                                 nothing is lost (durable)
Rate limiting                Sorted set          per RATE_LIMIT_FAIL_MODE
Idempotency + dedup +        String w/ TTL       duplicate work becomes
deviation cooldown                               possible; DB constraints
                                                 still prevent corruption
===========================  ==================  ==============================

Pub/Sub vs Streams — the decision
---------------------------------
Live positions are **at-most-once by nature**: a dashboard that missed the
position from 3 seconds ago does not want it, it wants the current one.  Pub/Sub
is O(1) fan-out with no retention and no consumer bookkeeping, which is exactly
right, and the authoritative copy is already in PostgreSQL.

Alert emails are the opposite: losing one is a product failure.  Those go to a
Redis **Stream** with a consumer group, so a message stays pending until it is
explicitly acknowledged and a crashed worker's work is reclaimable via
``XAUTOCLAIM``.

Same Redis, two primitives, chosen per durability requirement rather than by
habit.
"""

from __future__ import annotations

from typing import Final

import redis.asyncio as redis
from redis.asyncio.client import Redis
from redis.asyncio.connection import ConnectionPool

from app.core.config import Settings, get_settings
from app.core.logging import get_logger

logger = get_logger(__name__)

_pool: ConnectionPool | None = None
_client: Redis | None = None


# --------------------------------------------------------------------------- #
# Key / channel naming.  Centralised so no module invents its own convention.
# --------------------------------------------------------------------------- #
class RedisKeys:
    """Single source of truth for every Redis key and channel this app uses."""

    # --- live fan-out (Pub/Sub) ------------------------------------------- #
    TELEMETRY_CHANNEL_PREFIX: Final = "telemetry:org:"

    @staticmethod
    def telemetry_channel(organization_id: str) -> str:
        """Per-tenant channel.

        Tenant isolation is enforced at *subscribe* time: a socket is only ever
        subscribed to the channel of the organization in its own JWT, so
        organization A's positions are never written to a socket belonging to
        organization B.  A shared channel with client-side filtering would put
        the isolation guarantee in the wrong place.
        """
        return f"{RedisKeys.TELEMETRY_CHANNEL_PREFIX}{organization_id}"

    @staticmethod
    def alert_channel(organization_id: str) -> str:
        return f"alerts:org:{organization_id}"

    # --- alert email queue (Stream) --------------------------------------- #
    EMAIL_STREAM: Final = "stream:email:outbound"
    EMAIL_GROUP: Final = "email-workers"

    # --- idempotency ------------------------------------------------------ #
    @staticmethod
    def idempotency(scope: str, key: str) -> str:
        return f"idem:{scope}:{key}"

    # --- telemetry dedup (best-effort; DB unique index is authoritative) -- #
    @staticmethod
    def telemetry_dedup(message_id: str) -> str:
        return f"telemetry:seen:{message_id}"

    # --- deviation state machine ------------------------------------------ #
    @staticmethod
    def deviation_cooldown(trip_id: str) -> str:
        return f"deviation:cooldown:{trip_id}"

    # --- rate limiting ---------------------------------------------------- #
    @staticmethod
    def rate_limit(bucket: str, identity: str) -> str:
        return f"ratelimit:{bucket}:{identity}"

    # --- websocket accounting (observability only) ------------------------ #
    WS_CONNECTIONS: Final = "ws:connections"


def init_redis(settings: Settings | None = None) -> Redis:
    """Create the process-wide client.  Called once from the app lifespan."""
    global _pool, _client
    settings = settings or get_settings()
    if _client is None:
        _pool = ConnectionPool.from_url(
            settings.redis_url,
            decode_responses=True,
            max_connections=64,
            health_check_interval=30,
            socket_keepalive=True,
            socket_connect_timeout=5,
        )
        _client = redis.Redis(connection_pool=_pool)
        logger.info("redis client initialised")
    return _client


def get_redis() -> Redis:
    if _client is None:
        return init_redis()
    return _client


async def close_redis() -> None:
    global _pool, _client
    if _client is not None:
        await _client.aclose()
        _client = None
    if _pool is not None:
        await _pool.disconnect()
        _pool = None
    logger.info("redis client closed")


async def redis_healthy() -> bool:
    try:
        return bool(await get_redis().ping())
    except Exception as exc:  # noqa: BLE001 - health probe must never raise
        logger.warning("redis health check failed", extra={"error": str(exc)})
        return False
