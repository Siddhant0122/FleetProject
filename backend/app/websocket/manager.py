"""WebSocket fan-out: one Redis subscription per tenant, one queue per client.

The two problems this solves
----------------------------

**1. Subscription multiplication.**  The naive design gives every socket its own
Redis Pub/Sub subscription.  500 dashboards on one tenant = 500 subscriptions
and 500 copies of every message crossing the Redis connection.  Instead, sockets
are grouped by channel: the *first* subscriber for a tenant opens one
subscription and starts one pump task; later subscribers join the existing group;
the subscription closes when the last one leaves.  Redis then delivers each
message once per tenant per process, and the process fans it out in memory.

**2. Slow consumers.**  The brief is explicit that a slow WebSocket client must
not block telemetry.  Two independent guards:

* Ingestion is already decoupled — the telemetry processor publishes to Redis
  and moves on, so nothing on the write path ever waits for a browser.
* Within this process, each socket has its **own bounded queue** and its own
  sender task.  The tenant pump does ``put_nowait``; if a socket's queue is
  full, the *oldest* message in that socket's queue is dropped and the new one
  enqueued.  So one client on hotel wifi slows only itself.

Dropping the oldest rather than the newest is the right choice for live
positions: the freshest position is the valuable one, and a client that has
fallen behind wants to catch up to *now*, not to replay a backlog.  A client that
drops messages still converges, because every telemetry event is a full state
snapshot for that vehicle rather than a delta.

Horizontal scaling: this manager is per-process, and that is fine — Redis
Pub/Sub delivers to *every* subscribed process, so a client connected to replica
3 receives events published by replica 1.  There is no sticky-session
requirement and no inter-process coordination to get wrong.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from typing import Any

from app.core.logging import get_logger
from app.services.live_bus import LiveEventBus, Subscription

logger = get_logger(__name__)

#: Per-socket buffer.  200 events at ~2 s per vehicle is a deep buffer for a
#: single vehicle and a shallow one for a large fleet — which is the right
#: asymmetry, because a client that is 200 events behind on a busy fleet is
#: seconds behind and should skip ahead rather than replay.
CLIENT_QUEUE_SIZE = 200

#: Fallback wake-up for the sender loop.  Also the interval at which a socket
#: with no traffic re-checks whether it has been closed.
SENDER_POLL_SECONDS = 30.0


@dataclass
class ClientConnection:
    """One browser socket."""

    connection_id: uuid.UUID
    #: ``None`` for a super admin watching every organization.
    organization_id: uuid.UUID | None
    queue: asyncio.Queue[dict[str, Any]] = field(
        default_factory=lambda: asyncio.Queue(maxsize=CLIENT_QUEUE_SIZE)
    )
    dropped_messages: int = 0
    delivered_messages: int = 0

    def offer(self, payload: dict[str, Any]) -> None:
        """Enqueue without ever blocking the tenant pump.

        On overflow the oldest queued message is discarded.  ``get_nowait`` can
        still raise ``QueueEmpty`` if the sender drained the queue between the
        full check and here — hence the guard, and hence why this whole method is
        non-blocking rather than ``await queue.put(...)``.
        """
        try:
            self.queue.put_nowait(payload)
        except asyncio.QueueFull:
            try:
                self.queue.get_nowait()
                self.dropped_messages += 1
            except asyncio.QueueEmpty:  # pragma: no cover - tight race
                pass
            try:
                self.queue.put_nowait(payload)
            except asyncio.QueueFull:  # pragma: no cover
                self.dropped_messages += 1


@dataclass
class ChannelGroup:
    """All sockets in this process watching one Redis channel."""

    channel: str
    subscription: Subscription
    pump_task: asyncio.Task
    clients: dict[uuid.UUID, ClientConnection] = field(default_factory=dict)


class ConnectionManager:
    """Owns channel groups and their lifecycle."""

    def __init__(self, bus: LiveEventBus) -> None:
        self._bus = bus
        self._groups: dict[str, ChannelGroup] = {}
        # One lock for subscribe/unsubscribe.  Without it, two sockets for the
        # same new tenant arriving concurrently would both see "no group" and
        # both open a subscription — leaking one of them, since only one can be
        # stored in the dict.
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ #
    async def connect(
        self, organization_id: uuid.UUID | None
    ) -> ClientConnection:
        """Register a socket and ensure its channel group exists."""
        connection = ClientConnection(
            connection_id=uuid.uuid4(), organization_id=organization_id
        )
        channel = self._channel_key(organization_id)

        async with self._lock:
            group = self._groups.get(channel)
            if group is None:
                subscription = (
                    await self._bus.subscribe_all_organizations()
                    if organization_id is None
                    else await self._bus.subscribe(
                        self._bus.channel_for(organization_id)
                    )
                )
                group = ChannelGroup(
                    channel=channel,
                    subscription=subscription,
                    pump_task=asyncio.create_task(
                        self._pump(channel, subscription),
                        name=f"ws-pump-{channel}",
                    ),
                )
                self._groups[channel] = group
                logger.info(
                    "opened live channel group",
                    extra={"channel": channel},
                )
            group.clients[connection.connection_id] = connection

        logger.info(
            "websocket connected",
            extra={
                "ws_connection_id": str(connection.connection_id),
                "channel": channel,
                "channel_client_count": len(self._groups[channel].clients),
            },
        )
        return connection

    async def disconnect(self, connection: ClientConnection) -> None:
        """Deregister a socket, tearing the group down if it was the last one.

        Tearing down matters: a leaked subscription is a leaked Redis
        connection, and with dashboards connecting and disconnecting all day the
        pool exhausts long before anything else complains.
        """
        channel = self._channel_key(connection.organization_id)
        async with self._lock:
            group = self._groups.get(channel)
            if group is None:
                return
            group.clients.pop(connection.connection_id, None)
            remaining = len(group.clients)
            if remaining == 0:
                self._groups.pop(channel, None)
                group.pump_task.cancel()
                await group.subscription.close()
                logger.info("closed live channel group", extra={"channel": channel})

        logger.info(
            "websocket disconnected",
            extra={
                "ws_connection_id": str(connection.connection_id),
                "channel": channel,
                "messages_delivered": connection.delivered_messages,
                "messages_dropped": connection.dropped_messages,
            },
        )

    # ------------------------------------------------------------------ #
    async def _pump(self, channel: str, subscription: Subscription) -> None:
        """Read one channel and offer each message to its sockets.

        Never awaits a socket write — it only enqueues.  That is the property
        that keeps one stalled client from stalling the tenant.
        """
        try:
            async for payload in subscription.listen():
                group = self._groups.get(channel)
                if group is None:
                    return
                event_organization_id = payload.get("organization_id")
                for client in list(group.clients.values()):
                    # Second tenant check, at the moment of delivery.  The
                    # subscription already guarantees this for an exact-channel
                    # group; it is re-verified because a pattern subscription
                    # (super admin) legitimately carries several tenants, and
                    # because this is the one boundary where a mistake means
                    # cross-tenant disclosure.
                    if (
                        client.organization_id is not None
                        and event_organization_id is not None
                        and str(client.organization_id) != str(event_organization_id)
                    ):
                        logger.error(
                            "tenant mismatch on live delivery; message withheld",
                            extra={
                                "channel": channel,
                                "ws_connection_id": str(client.connection_id),
                            },
                        )
                        continue
                    client.offer(payload)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            # A pump crash must not take the process down.  Sockets stay open
            # and idle; the client's own heartbeat timeout will reconnect it,
            # which re-creates the group.
            logger.error(
                "live channel pump failed", extra={"channel": channel}, exc_info=exc
            )

    # ------------------------------------------------------------------ #
    @staticmethod
    def _channel_key(organization_id: uuid.UUID | None) -> str:
        return "telemetry:all" if organization_id is None else f"telemetry:org:{organization_id}"

    @property
    def connection_count(self) -> int:
        return sum(len(group.clients) for group in self._groups.values())

    @property
    def channel_count(self) -> int:
        return len(self._groups)

    async def shutdown(self) -> None:
        """Close every group on application shutdown."""
        async with self._lock:
            for group in list(self._groups.values()):
                group.pump_task.cancel()
                await group.subscription.close()
            self._groups.clear()
        logger.info("connection manager shut down")
