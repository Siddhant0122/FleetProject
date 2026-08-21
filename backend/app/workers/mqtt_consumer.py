"""MQTT consumer: broker -> bounded queue -> async processors.

Why paho with a thread, and not an async MQTT client
----------------------------------------------------
paho's threaded loop is the most battle-tested MQTT client in Python, and its
reconnect/backoff behaviour is exactly what an always-on ingestion path needs.
The cost is that its callbacks run on a *network thread*, not the event loop.
That constraint is turned into the design rather than fought:

    paho network thread                    asyncio event loop
    ───────────────────                    ──────────────────
    on_message(msg)  ──call_soon_threadsafe──▶  bounded Queue  ──▶ N processors
                                                                    │
                                                                    ▼
                                                              PostgreSQL / Redis

The network thread does *no* work beyond enqueueing.  If it did database work,
the broker's TCP receive buffer would fill during any database slowdown, the
broker would start queueing (QoS 1) or dropping (QoS 0), and the problem would
propagate outward from a slow disk to every publisher.

The bounded queue is the backpressure mechanism
-----------------------------------------------
``MQTT_INGEST_QUEUE_SIZE`` (default 10 000) caps in-flight messages.  On
overflow, the **oldest** message is discarded and the new one enqueued, and the
drop is counted and logged.  Three deliberate choices there:

* *Bounded* — an unbounded queue converts a database slowdown into an
  out-of-memory kill, which is a much worse outcome than losing telemetry.
* *Drop oldest* — for a position stream the newest reading is the valuable one.
  Dropping the newest would mean a permanently stale live map during a backlog.
* *Loud* — the drop counter is the signal that a deployment needs more
  processors or a faster database.  A silent drop is how a system appears
  healthy while losing data.

Note this is backpressure, not rate limiting.  A user-shaped rate limit on
telemetry would reject legitimate traffic from a large fleet; see
``api/middleware/rate_limit.py``.

Subscription QoS
----------------
QoS 1 (at-least-once).  QoS 0 would silently lose readings across broker
restarts and network blips.  QoS 2 (exactly-once) doubles the round trips for a
guarantee we already have more cheaply: the unique index on
``(trip_id, message_id)`` makes duplicates idempotent at the database, so
at-least-once delivery plus that index *is* exactly-once persistence.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
import ssl
import threading
import time
import uuid
from typing import Any

import paho.mqtt.client as mqtt

from app.core.config import Settings
from app.core.logging import get_logger
from app.workers.telemetry_processor import RawMessage, TelemetryPipeline

logger = get_logger(__name__)


class MqttConsumer:
    """Owns the broker connection, the hand-off queue and the processor tasks."""

    def __init__(
        self,
        *,
        settings: Settings,
        pipeline: TelemetryPipeline,
        loop: asyncio.AbstractEventLoop | None = None,
    ) -> None:
        self._settings = settings
        self._pipeline = pipeline
        self._loop = loop
        self._queue: asyncio.Queue[RawMessage] = asyncio.Queue(
            maxsize=settings.MQTT_INGEST_QUEUE_SIZE
        )
        self._client: mqtt.Client | None = None
        self._tasks: list[asyncio.Task] = []
        self._stopping = threading.Event()

        # Counters, read by /ready and the shutdown log.  A plain int is fine:
        # only the network thread increments dropped_messages, only the loop
        # increments the rest.
        self.dropped_messages = 0
        self.enqueued_messages = 0
        self.connection_attempts = 0
        self.last_connected_at: float | None = None

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #
    async def start(self) -> None:
        self._loop = self._loop or asyncio.get_running_loop()

        # A random client-id suffix is required, not cosmetic: MQTT brokers
        # enforce client-id uniqueness by *disconnecting the older session*.
        # Two API replicas sharing an id would kick each other off in a loop,
        # and on a shared public broker so would anyone else running this
        # project with the default id.
        client_id = f"{self._settings.MQTT_CLIENT_ID_PREFIX}-{uuid.uuid4().hex[:12]}"

        client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=client_id,
            protocol=mqtt.MQTTv5,
            # clean_start on a fresh session: we do not want a broker-side
            # backlog replayed after a long outage.  Stale positions are worse
            # than no positions (see TELEMETRY_MAX_AGE_SECONDS, which would
            # reject them anyway).
        )
        if self._settings.MQTT_USERNAME:
            client.username_pw_set(
                self._settings.MQTT_USERNAME, self._settings.MQTT_PASSWORD or None
            )
        if self._settings.MQTT_TLS_ENABLED:
            client.tls_set(cert_reqs=ssl.CERT_REQUIRED, tls_version=ssl.PROTOCOL_TLS_CLIENT)

        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message

        # paho's own reconnect backoff.  Capped at 60 s so a broker outage does
        # not turn into a reconnect storm when it recovers and every replica
        # retries simultaneously.
        client.reconnect_delay_set(min_delay=1, max_delay=60)

        self._client = client
        self.connection_attempts += 1

        try:
            # connect_async + loop_start so a broker that is down at boot does
            # not block application startup.  The API must come up and serve
            # REST traffic even when MQTT is unreachable — history and the
            # dashboard do not depend on ingestion.
            client.connect_async(
                self._settings.MQTT_BROKER,
                self._settings.MQTT_PORT,
                keepalive=60,
            )
            client.loop_start()
        except (OSError, socket.gaierror) as exc:
            logger.error(
                "mqtt initial connect failed; will keep retrying in the background",
                extra={
                    "mqtt_broker": self._settings.MQTT_BROKER,
                    "error": str(exc),
                },
            )

        for index in range(self._settings.MQTT_PROCESSOR_CONCURRENCY):
            self._tasks.append(
                asyncio.create_task(
                    self._processor_loop(index), name=f"telemetry-processor-{index}"
                )
            )

        logger.info(
            "mqtt consumer started",
            extra={
                "mqtt_broker": self._settings.MQTT_BROKER,
                "mqtt_port": self._settings.MQTT_PORT,
                "mqtt_topic": self._settings.mqtt_telemetry_topic_wildcard,
                "processor_concurrency": self._settings.MQTT_PROCESSOR_CONCURRENCY,
                "queue_size": self._settings.MQTT_INGEST_QUEUE_SIZE,
            },
        )

    async def stop(self) -> None:
        """Graceful shutdown: stop intake, drain, then cancel.

        Draining matters — messages already accepted from the broker have been
        acknowledged at QoS 1, so the broker will not resend them.  Dropping the
        in-memory queue on shutdown would lose exactly those.  The drain is
        time-boxed so a wedged database cannot block the deployment.
        """
        self._stopping.set()

        if self._client is not None:
            self._client.loop_stop()
            with contextlib.suppress(Exception):
                self._client.disconnect()

        try:
            await asyncio.wait_for(self._queue.join(), timeout=10.0)
        except asyncio.TimeoutError:
            logger.warning(
                "timed out draining the telemetry queue on shutdown",
                extra={"queue_depth": self._queue.qsize()},
            )

        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

        logger.info(
            "mqtt consumer stopped",
            extra={
                "enqueued_messages": self.enqueued_messages,
                "dropped_messages": self.dropped_messages,
                **self._pipeline.stats_snapshot(),
            },
        )

    # ------------------------------------------------------------------ #
    # paho callbacks — these run on the MQTT network thread
    # ------------------------------------------------------------------ #
    def _on_connect(
        self, client: mqtt.Client, _userdata: Any, _flags: Any, reason_code: Any, _props: Any = None
    ) -> None:
        if getattr(reason_code, "is_failure", False) or (
            isinstance(reason_code, int) and reason_code != 0
        ):
            logger.error(
                "mqtt connection refused", extra={"mqtt_reason": str(reason_code)}
            )
            return

        self.last_connected_at = time.time()
        topic = self._settings.mqtt_telemetry_topic_wildcard
        # Subscribe *inside* on_connect, not once at startup: a reconnect starts
        # a fresh session, and a subscription registered only at boot would be
        # silently lost after the first network blip — the classic "ingestion
        # stopped and nothing logged an error" failure.
        # Guarded because this runs inside a paho callback. An exception here
        # does not propagate anywhere useful: paho logs it, the connection stays
        # up, and ingestion is silently dead with the API still reporting
        # healthy. Settings now rejects a malformed prefix at boot, so this is
        # defence in depth -- but a silent no-subscribe is bad enough to warrant
        # both.
        try:
            client.subscribe(topic, qos=self._settings.MQTT_QOS)
        except ValueError as exc:
            logger.error(
                "INGESTION DISABLED: broker connected but the subscription "
                "filter was rejected, so no telemetry will be received",
                extra={
                    "mqtt_topic": topic,
                    "mqtt_topic_prefix": self._settings.MQTT_TOPIC_PREFIX,
                    "error": str(exc),
                },
            )
            return

        logger.info(
            "mqtt connected and subscribed",
            extra={"mqtt_topic": topic, "mqtt_qos": self._settings.MQTT_QOS},
        )

    def _on_disconnect(
        self, _client: mqtt.Client, _userdata: Any, _flags: Any = None,
        reason_code: Any = None, _props: Any = None
    ) -> None:
        if self._stopping.is_set():
            return
        logger.warning(
            "mqtt disconnected; paho will reconnect with backoff",
            extra={"mqtt_reason": str(reason_code)},
        )

    def _on_message(
        self, _client: mqtt.Client, _userdata: Any, message: mqtt.MQTTMessage
    ) -> None:
        """Hand the message to the event loop.  Must not block.

        ``call_soon_threadsafe`` is the only safe way to touch an asyncio object
        from another thread.  Calling ``queue.put_nowait`` directly from here
        would be a data race on the queue's internals and on the waiter list.
        """
        if self._stopping.is_set() or self._loop is None:
            return
        raw = RawMessage(
            topic=message.topic,
            payload=message.payload,
            received_at_monotonic=time.monotonic(),
        )
        try:
            self._loop.call_soon_threadsafe(self._enqueue, raw)
        except RuntimeError:
            # Loop closed during shutdown.  Nothing to do and nothing to log
            # loudly about.
            pass

    def _enqueue(self, raw: RawMessage) -> None:
        """Runs on the event loop.  Applies the drop-oldest overflow policy."""
        try:
            self._queue.put_nowait(raw)
            self.enqueued_messages += 1
            return
        except asyncio.QueueFull:
            pass

        try:
            self._queue.get_nowait()
            self._queue.task_done()
            self.dropped_messages += 1
        except asyncio.QueueEmpty:  # pragma: no cover - tight race
            pass

        try:
            self._queue.put_nowait(raw)
            self.enqueued_messages += 1
        except asyncio.QueueFull:  # pragma: no cover
            self.dropped_messages += 1

        # Log at most once per 100 drops: during a real backlog this fires
        # thousands of times a second, and a log line per drop would make the
        # incident harder to diagnose, not easier.
        if self.dropped_messages % 100 == 1:
            logger.error(
                "telemetry ingest queue full; dropping oldest messages",
                extra={
                    "dropped_messages": self.dropped_messages,
                    "queue_size": self._settings.MQTT_INGEST_QUEUE_SIZE,
                },
            )

    # ------------------------------------------------------------------ #
    # Processors — these run on the event loop
    # ------------------------------------------------------------------ #
    async def _processor_loop(self, index: int) -> None:
        """Consume the queue.

        Several of these run concurrently (``MQTT_PROCESSOR_CONCURRENCY``), which
        is safe because every ordering-sensitive operation is protected in the
        database rather than by processing order:

        * duplicate readings   -> unique index on (trip_id, message_id)
        * out-of-order presence-> ``last_seen_at < :seen_at`` guard on the UPDATE
        * out-of-order distance-> non-positive elapsed contributes zero
        * concurrent deviation -> partial unique index on the open episode

        So the concurrency knob can be turned up for throughput without
        introducing a correctness question.
        """
        while True:
            raw = await self._queue.get()
            try:
                await self._pipeline.handle(raw)
            except asyncio.CancelledError:
                self._queue.task_done()
                raise
            except Exception as exc:  # noqa: BLE001 - a processor must never die
                logger.error(
                    "processor loop error",
                    extra={"processor_index": index},
                    exc_info=exc,
                )
            finally:
                self._queue.task_done()

    # ------------------------------------------------------------------ #
    @property
    def connected(self) -> bool:
        return bool(self._client and self._client.is_connected())

    def health(self) -> dict[str, Any]:
        return {
            "connected": self.connected,
            "queue_depth": self._queue.qsize(),
            "enqueued_messages": self.enqueued_messages,
            "dropped_messages": self.dropped_messages,
            **self._pipeline.stats_snapshot(),
        }
