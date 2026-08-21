"""The Redis boundary between telemetry ingestion and live delivery.

Why this indirection exists at all
----------------------------------
The naive design has WebSocket handlers subscribe to MQTT directly.  It fails in
three specific ways:

1. **Fan-out coupling.**  Every browser tab becomes an MQTT subscriber.  1 000
   dashboards = 1 000 broker subscriptions, and the broker becomes the
   bottleneck for a problem it is not solving.
2. **No persistence point.**  Telemetry must be stored *and* delivered.  If the
   socket consumes the broker directly, the write path and the read path are
   independent and can disagree — the map can show a position that was never
   persisted.
3. **Slow consumers block ingestion.**  A browser on hotel wifi with a full TCP
   window would apply backpressure all the way to the broker if it sat in the
   ingestion path.  The brief calls this out explicitly, and it is the failure
   that actually takes systems down.

So the path is: MQTT -> consumer -> processor -> **PostgreSQL (durable)** ->
Redis publish (fire-and-forget) -> WebSocket manager -> sockets.  Publishing to
Redis is a single non-blocking command; the ingestion path's latency is
independent of how many dashboards are connected or how slow any of them is.

Ordering of the two writes is deliberate: persist first, then publish.  A crash
between them loses a live update (the next reading, ~2 s later, corrects the
map) and loses nothing durable.  The reverse order would let a dashboard show a
reading that no longer exists after a rollback.

Publish failures never fail ingestion
-------------------------------------
``publish_telemetry`` swallows Redis errors and logs them.  A Redis outage must
degrade the product to "history works, live map is stale" — not to "telemetry is
being dropped".
"""

from __future__ import annotations

import json
import uuid
from typing import Any, AsyncIterator

from redis.asyncio.client import Redis
from redis.exceptions import RedisError

from app.core.logging import get_logger
from app.core.redis import RedisKeys

logger = get_logger(__name__)


class LiveEventBus:
    """Publishes tenant-scoped live events and hands out subscriptions.

    Both halves live here so the channel-naming convention has exactly one
    owner.  A publisher and a subscriber that disagree about the channel name
    fail silently — the dashboard just never updates — which is a genuinely
    annoying bug to find, so the two are kept in one place.
    """

    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    # ------------------------------------------------------------------ #
    # Publish
    # ------------------------------------------------------------------ #
    async def publish(
        self, organization_id: uuid.UUID, payload: dict[str, Any]
    ) -> int:
        """Publish to one tenant's channel.  Returns the subscriber count.

        Tenant isolation is *structural* here: the channel name is derived from
        the ``organization_id`` the processor resolved from the database, and a
        socket is only ever subscribed to its own tenant's channel.  There is no
        shared channel and therefore no filtering step that could be forgotten.

        A return of 0 means nobody is watching — completely normal, and cheap:
        Redis discards the message with no retention cost.  That is precisely
        the property that makes Pub/Sub right for live positions and wrong for
        alert emails.
        """
        channel = RedisKeys.telemetry_channel(str(organization_id))
        try:
            return int(await self._redis.publish(channel, json.dumps(payload, default=str)))
        except RedisError as exc:
            # Never propagate: see module docstring.
            logger.error(
                "live publish failed; live view will lag until redis recovers",
                extra={"organization_id": str(organization_id), "error": str(exc)},
            )
            return 0

    # ------------------------------------------------------------------ #
    # Subscribe
    # ------------------------------------------------------------------ #
    async def subscribe(self, channel: str) -> "Subscription":
        pubsub = self._redis.pubsub(ignore_subscribe_messages=True)
        await pubsub.subscribe(channel)
        logger.info("subscribed to live channel", extra={"channel": channel})
        return Subscription(pubsub, channel)

    async def subscribe_all_organizations(self) -> "Subscription":
        """Pattern-subscribe to every tenant's channel.

        Only reachable from a super-admin socket that did not select a single
        organization.  ``PSUBSCRIBE telemetry:org:*`` is used rather than
        enumerating organizations and subscribing to each, because the
        enumeration would go stale the moment a tenant is created — a new
        organization's telemetry would be invisible to an already-connected
        platform operator until they reconnected.

        The cost of a pattern subscription is that Redis matches the glob per
        published message.  Acceptable for the handful of operator sockets this
        serves, and specifically *not* how ordinary tenant sockets work: those
        use an exact channel, so their delivery path stays O(1).
        """
        pattern = f"{RedisKeys.TELEMETRY_CHANNEL_PREFIX}*"
        pubsub = self._redis.pubsub(ignore_subscribe_messages=True)
        await pubsub.psubscribe(pattern)
        logger.info("pattern-subscribed to all live channels", extra={"channel": pattern})
        return Subscription(pubsub, pattern, is_pattern=True)

    def channel_for(self, organization_id: uuid.UUID) -> str:
        return RedisKeys.telemetry_channel(str(organization_id))


class Subscription:
    """One Redis Pub/Sub subscription, owned by one WebSocket connection.

    Explicit ``close`` (and async-context-manager support) because a leaked
    subscription is a leaked Redis connection.  With thousands of dashboards
    connecting and disconnecting all day, "cleaned up on GC" is not good enough
    — the pool exhausts first.
    """

    def __init__(self, pubsub, channel: str, *, is_pattern: bool = False) -> None:  # noqa: ANN001
        self._pubsub = pubsub
        self._channel = channel
        self._is_pattern = is_pattern
        self._closed = False

    async def listen(self) -> AsyncIterator[dict[str, Any]]:
        """Yield decoded messages until closed.

        A message that is not valid JSON is logged and skipped rather than
        killing the socket: one bad publisher should not disconnect every
        dashboard on that tenant.
        """
        expected = "pmessage" if self._is_pattern else "message"
        async for message in self._pubsub.listen():
            if self._closed:
                return
            if message is None or message.get("type") != expected:
                continue
            raw = message.get("data")
            try:
                yield json.loads(raw)
            except (TypeError, ValueError):
                logger.warning(
                    "discarding malformed live message",
                    extra={"channel": self._channel},
                )
                continue

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self._is_pattern:
                await self._pubsub.punsubscribe(self._channel)
            else:
                await self._pubsub.unsubscribe(self._channel)
            await self._pubsub.aclose()
        except Exception as exc:  # noqa: BLE001 - teardown must not raise
            logger.warning(
                "error closing live subscription",
                extra={"channel": self._channel, "error": str(exc)},
            )

    async def __aenter__(self) -> "Subscription":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()
