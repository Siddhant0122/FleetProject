"""Application entrypoint and process composition.

One process, or several?
-----------------------
This module can run the API alone, or the API plus the MQTT consumer and the
email worker in the same process.  ``RUN_WORKERS`` (env) decides.

For this deployment they run together, and that is a deliberate choice with a
clear upgrade path:

* The consumer's work is I/O-bound (await a query, await a Redis publish) and
  handed off to a bounded queue, so it does not contend with request handling
  for CPU in any meaningful way.
* One process means one deployment unit, one log stream and one set of
  credentials for a reviewer to run — which is worth a lot for an assignment
  someone else has to start.
* It is *not* the right answer at scale, and the code is already shaped for the
  split: ``MqttConsumer`` and ``EmailWorker`` take their collaborators as
  constructor arguments and know nothing about FastAPI.  Running them as
  separate deployments is a change to this file and a second container command,
  not a refactor.

The scaling caveat that matters: with workers in-process, every API replica also
runs a consumer, so scaling the API for HTTP traffic also multiplies MQTT
subscribers.  Because each consumer gets a unique client id they all receive
every message and would each try to persist it — the unique index on
``(trip_id, message_id)`` makes that *safe* but not *efficient*.  Past one
replica, set ``RUN_WORKERS=false`` on the API and run one worker deployment (see
the README's horizontal-scaling section, and use an MQTT shared subscription to
split the load).
"""

from __future__ import annotations

import os
import socket
import uuid
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware

from app.api.error_handlers import register_exception_handlers
from app.api.middleware.rate_limit import RateLimitBuckets, user_rate_limit
from app.api.middleware.request_context import RequestContextMiddleware
from app.api.routes import (
    alerts,
    auth,
    exports,
    health,
    organizations,
    routes as route_routes,
    telemetry,
    trips,
    vehicles,
)
from app.core.config import Settings, get_settings
from app.core.database import dispose_engine, init_engine
from app.core.logging import configure_logging, get_logger
from app.core.redis import close_redis, init_redis
from app.services.deviation_service import RouteGeometryCache
from app.services.email.provider import build_email_provider
from app.services.email.service import EmailQueue, EmailService
from app.services.idempotency import IdempotencyStore
from app.services.live_bus import LiveEventBus
from app.services.rate_limiter import RateLimiter
from app.websocket import handlers as websocket_handlers
from app.websocket.manager import ConnectionManager
from app.workers.email_worker import EmailWorker
from app.workers.mqtt_consumer import MqttConsumer
from app.workers.telemetry_processor import TelemetryPipeline

logger = get_logger(__name__)


def _run_workers() -> bool:
    return os.getenv("RUN_WORKERS", "true").lower() in {"1", "true", "yes"}


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Start and stop shared resources.

    Order matters on the way up (infrastructure before the things that use it)
    and is reversed on the way down.  Shutdown is defensive: each step is
    independent, because a failure while stopping the MQTT consumer must not
    prevent the database pool from being closed.
    """
    settings: Settings = get_settings()
    configure_logging(settings.LOG_LEVEL, json_output=settings.LOG_JSON)

    logger.info(
        "starting application",
        extra={
            "environment": settings.ENVIRONMENT.value,
            "run_workers": _run_workers(),
        },
    )

    # --- infrastructure -------------------------------------------------- #
    init_engine(settings)
    redis = init_redis(settings)
    app.state.redis = redis

    # --- process-wide singletons ----------------------------------------- #
    # These are held on app.state rather than constructed per request because
    # they carry state worth keeping: a compiled Lua script SHA, a parsed-route
    # cache, a set of live subscriptions.
    app.state.rate_limiter = RateLimiter(redis, settings)
    app.state.live_bus = LiveEventBus(redis)
    app.state.email_queue = EmailQueue(redis)
    app.state.idempotency_store = IdempotencyStore(redis)
    app.state.geometry_cache = RouteGeometryCache()
    app.state.connection_manager = ConnectionManager(app.state.live_bus)
    app.state.mqtt_consumer = None
    app.state.email_worker = None

    # --- workers --------------------------------------------------------- #
    if _run_workers():
        pipeline = TelemetryPipeline(
            settings=settings,
            redis=redis,
            live_bus=app.state.live_bus,
            email_queue=app.state.email_queue,
            geometry_cache=app.state.geometry_cache,
        )
        consumer = MqttConsumer(settings=settings, pipeline=pipeline)
        await consumer.start()
        app.state.mqtt_consumer = consumer

        email_worker = EmailWorker(
            redis=redis,
            email_service=EmailService(build_email_provider(settings), settings),
            settings=settings,
            # Hostname + a random suffix: unique per process (so Redis tracks
            # pending entries correctly) while still identifying which host a
            # stuck consumer is on.
            consumer_name=f"{socket.gethostname()}-{uuid.uuid4().hex[:8]}",
        )
        await email_worker.start()
        app.state.email_worker = email_worker

    try:
        yield
    finally:
        logger.info("shutting down application")
        # Reverse order, each step isolated.
        for label, shutdown in (
            ("websocket manager", app.state.connection_manager.shutdown()),
            (
                "email worker",
                app.state.email_worker.stop() if app.state.email_worker else None,
            ),
            (
                "mqtt consumer",
                app.state.mqtt_consumer.stop() if app.state.mqtt_consumer else None,
            ),
            ("redis", close_redis()),
            ("database", dispose_engine()),
        ):
            if shutdown is None:
                continue
            try:
                await shutdown
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "error during shutdown", extra={"component": label}, exc_info=exc
                )


def create_app(settings: Settings | None = None) -> FastAPI:
    """Application factory.

    A factory rather than a module-level ``app = FastAPI()`` so tests can build
    an isolated instance with overridden settings and dependency overrides,
    instead of mutating a global that other tests share.
    """
    settings = settings or get_settings()

    app = FastAPI(
        title="Fleet Telemetry Platform",
        version="1.0.0",
        description=(
            "Multi-tenant fleet telemetry: MQTT ingestion, live WebSocket "
            "dashboard, route-deviation alerting and historical export.\n\n"
            "**Authentication** — `POST /api/v1/auth/login` returns a JWT; send "
            "it as `Authorization: Bearer <token>`.\n\n"
            "**Tenancy** — every response is scoped to the caller's "
            "organization. Super admins may narrow to one tenant with "
            "`?organization_id=`; organization users cannot widen their scope by "
            "any means.\n\n"
            "**Errors** — every failure returns "
            "`{\"error\": {\"code\", \"message\", \"details?\", \"request_id?\"}}`."
        ),
        lifespan=lifespan,
        # Docs are enabled outside production.  In production they are off:
        # publishing a complete, accurate map of the API surface to
        # unauthenticated callers is free reconnaissance.
        docs_url=None if settings.ENVIRONMENT.is_production else "/docs",
        redoc_url=None if settings.ENVIRONMENT.is_production else "/redoc",
        openapi_url=None if settings.ENVIRONMENT.is_production else "/openapi.json",
    )

    # ---- middleware (outermost first) ----------------------------------- #
    # Starlette applies middleware in reverse registration order, so
    # RequestContextMiddleware is registered last to be outermost — it must wrap
    # everything, including CORS failures, so that every response carries a
    # request id.
    app.add_middleware(GZipMiddleware, minimum_size=1024)
    app.add_middleware(
        CORSMiddleware,
        # Explicit origins, never "*".  With allow_credentials a wildcard is
        # rejected by browsers anyway, and an over-broad origin list on an API
        # that returns customer location data is not worth the convenience.
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "X-Request-ID"],
        # Let the browser read these so the frontend can surface a request id in
        # a support message and honour Retry-After on a 429.
        expose_headers=["X-Request-ID", "Retry-After", "Server-Timing", "Content-Disposition"],
        max_age=600,
    )
    app.add_middleware(RequestContextMiddleware)

    register_exception_handlers(app)

    # ---- routers -------------------------------------------------------- #
    # Health is unauthenticated and unprefixed: probes cannot log in, and an
    # orchestrator should not have to know the API version.
    app.include_router(health.router)

    prefix = settings.API_PREFIX

    # Auth carries its own per-IP limit and must stay reachable without a token.
    app.include_router(auth.router, prefix=prefix)

    # Every other router gets the blanket per-user API limit.  Applied at
    # include-time so a newly added endpoint is protected by default — the
    # opposite default (opt-in per route) is how an unprotected endpoint ships.
    protected = [Depends(user_rate_limit(RateLimitBuckets.API))]
    for router in (
        organizations.router,
        vehicles.router,
        trips.router,
        telemetry.router,
        route_routes.router,
        exports.router,
        alerts.router,
    ):
        app.include_router(router, prefix=prefix, dependencies=protected)

    # WebSocket is unprefixed and handles its own auth + handshake limit,
    # because a browser cannot send an Authorization header on an upgrade.
    app.include_router(websocket_handlers.router)

    return app


app = create_app()
