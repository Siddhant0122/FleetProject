"""Standalone worker entrypoint: ``python -m app.workers.run``.

Runs the MQTT consumer and the email worker **without** the HTTP API. This is the
other half of the scaling story described in ``app/main.py``: past one replica,
set ``RUN_WORKERS=false`` on the API and run this instead, so that scaling the API
for HTTP traffic does not also multiply MQTT subscribers.

The reason this file is short is the point. ``MqttConsumer``, ``TelemetryPipeline``
and ``EmailWorker`` take their collaborators as constructor arguments and know
nothing about FastAPI, so splitting them out is composition rather than a
refactor. If they had reached for ``app.state`` or a request-scoped dependency,
this module could not exist without rewriting them.

Shutdown handles SIGTERM explicitly because that is what an orchestrator sends. A
worker that ignored it would be SIGKILLed after the grace period, dropping
messages already acknowledged to the broker at QoS 1 — which the broker will not
resend. Draining the queue before exit is what makes a rolling deploy lossless.
"""

from __future__ import annotations

import asyncio
import signal
import socket
import uuid

from app.core.config import get_settings
from app.core.database import dispose_engine, init_engine
from app.core.logging import configure_logging, get_logger
from app.core.redis import close_redis, init_redis
from app.services.deviation_service import RouteGeometryCache
from app.services.email.provider import build_email_provider
from app.services.email.service import EmailQueue, EmailService
from app.services.live_bus import LiveEventBus
from app.workers.email_worker import EmailWorker
from app.workers.mqtt_consumer import MqttConsumer
from app.workers.telemetry_processor import TelemetryPipeline

logger = get_logger(__name__)


async def _serve() -> None:
    settings = get_settings()
    configure_logging(settings.LOG_LEVEL, json_output=settings.LOG_JSON)

    init_engine(settings)
    redis = init_redis(settings)

    live_bus = LiveEventBus(redis)
    email_queue = EmailQueue(redis)

    pipeline = TelemetryPipeline(
        settings=settings,
        redis=redis,
        live_bus=live_bus,
        email_queue=email_queue,
        # Process-wide, so parsed route geometry is actually reused across
        # messages. A per-message cache would never register a hit.
        geometry_cache=RouteGeometryCache(),
    )
    consumer = MqttConsumer(settings=settings, pipeline=pipeline)
    email_worker = EmailWorker(
        redis=redis,
        email_service=EmailService(build_email_provider(settings), settings),
        settings=settings,
        # Unique per process: the consumer name is how Redis tracks which stream
        # entries are pending for whom, so two workers sharing a name would each
        # treat the other pending entries as their own.
        consumer_name=f"{socket.gethostname()}-{uuid.uuid4().hex[:8]}",
    )

    await consumer.start()
    await email_worker.start()

    logger.info(
        "worker process ready",
        extra={
            "mqtt_broker": settings.MQTT_BROKER,
            "mqtt_topic": settings.mqtt_telemetry_topic_wildcard,
            "processor_concurrency": settings.MQTT_PROCESSOR_CONCURRENCY,
        },
    )

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()

    def _request_stop(signal_name: str) -> None:
        logger.info("shutdown signal received", extra={"signal": signal_name})
        stop.set()

    for sig_name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, sig_name, None)
        if sig is None:
            continue
        try:
            loop.add_signal_handler(sig, _request_stop, sig_name)
        except NotImplementedError:
            # Windows: add_signal_handler is unsupported on the proactor loop.
            # signal.signal still delivers SIGINT, which is enough for local dev;
            # containers run on Linux where the handler above is used.
            signal.signal(sig, lambda *_a, name=sig_name: _request_stop(name))

    try:
        await stop.wait()
    finally:
        # Reverse order, each step isolated: a failure stopping the consumer must
        # not prevent the database pool from closing.
        for label, shutdown in (
            ("email worker", email_worker.stop()),
            ("mqtt consumer", consumer.stop()),
            ("redis", close_redis()),
            ("database", dispose_engine()),
        ):
            try:
                await shutdown
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "error during shutdown",
                    extra={"component": label},
                    exc_info=exc,
                )
        logger.info("worker process stopped")


def main() -> None:
    asyncio.run(_serve())


if __name__ == "__main__":
    main()
