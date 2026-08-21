"""Per-message telemetry processing: transaction, then effects.

This is the class that owns the "commit, then publish" ordering described in
``AlertService``.  Concretely, for each MQTT message:

    async with session_scope() as session:      # BEGIN
        result = await telemetry_service.ingest(...)
    # COMMIT happened here, on clean exit
    for event in result.effects.live_events:    # publish to Redis
    for job  in result.effects.email_jobs:      # enqueue on the Redis stream

Publishing inside the transaction would let a rolled-back transaction announce
telemetry that was never stored, and — worse — send a customer an email about a
deviation the database does not contain.  Publishing after means the only
failure mode is a *missed* live update (self-correcting: the next reading
arrives in ~2 s) or a missed email (visible, because the alert row stays
PENDING).

Error policy, which is what makes the pipeline fault-tolerant:

* ``INVALID``  — malformed or physically impossible payload.  Permanent failure;
  counted and dropped.  Retrying cannot help and would spin forever.
* ``NO_ACTIVE_TRIP`` / ``UNKNOWN_VEHICLE`` — expected traffic, not an error.  The
  simulator publishes between trips by design.  Counted at DEBUG.
* ``DUPLICATE`` — MQTT at-least-once delivery working as specified.  Success.
* An unexpected exception (database down, bug) — logged with a traceback and the
  message is dropped rather than retried in a hot loop.  Telemetry is a
  continuous stream: the next reading is 2 seconds away, so dropping one is
  cheaper and far safer than a retry storm against a database that is already
  struggling.
"""

from __future__ import annotations

import json
import uuid
from collections import Counter
from dataclasses import dataclass

from redis.asyncio.client import Redis

from app.core.config import Settings
from app.core.database import session_scope
from app.core.logging import get_logger, log_context
from app.repositories.alert_repository import AlertRepository
from app.repositories.deviation_repository import DeviationRepository
from app.repositories.route_repository import RouteRepository
from app.repositories.telemetry_repository import TelemetryRepository
from app.repositories.trip_repository import TripRepository
from app.repositories.user_repository import UserRepository
from app.repositories.vehicle_repository import VehicleRepository
from app.services.alert_service import AlertService
from app.services.deviation_service import DeviationService, RouteGeometryCache
from app.services.email.service import EmailQueue
from app.services.live_bus import LiveEventBus
from app.services.telemetry_service import IngestionStatus, TelemetryService

logger = get_logger(__name__)


@dataclass(slots=True)
class RawMessage:
    """What the MQTT network thread hands to the async side."""

    topic: str
    payload: bytes
    received_at_monotonic: float


class TelemetryPipeline:
    """Wires and runs the ingestion path for one message at a time.

    Long-lived collaborators (settings, Redis, the geometry cache) are held on
    the instance; per-message collaborators (session, repositories, services) are
    built inside ``handle`` because they are bound to one transaction.  Sharing a
    session across messages would mean one message's failure rolls back
    another's.
    """

    def __init__(
        self,
        *,
        settings: Settings,
        redis: Redis,
        live_bus: LiveEventBus,
        email_queue: EmailQueue,
        geometry_cache: RouteGeometryCache,
    ) -> None:
        self._settings = settings
        self._redis = redis
        self._live_bus = live_bus
        self._email_queue = email_queue
        # Shared across messages on purpose — a per-message cache would never
        # register a hit, which is the entire point of caching parsed geometry.
        self._geometry_cache = geometry_cache
        self.stats: Counter[str] = Counter()

    async def handle(self, message: RawMessage) -> IngestionStatus:
        vehicle_id = self._vehicle_id_from_topic(message.topic)
        if vehicle_id is None:
            self.stats[IngestionStatus.INVALID.value] += 1
            logger.debug(
                "dropping message on unparseable topic",
                extra={"mqtt_topic": message.topic},
            )
            return IngestionStatus.INVALID

        try:
            payload = json.loads(message.payload)
        except (TypeError, ValueError):
            self.stats[IngestionStatus.INVALID.value] += 1
            logger.debug(
                "dropping non-JSON telemetry payload",
                extra={"mqtt_topic": message.topic},
            )
            return IngestionStatus.INVALID

        with log_context(vehicle_id=str(vehicle_id)):
            try:
                return await self._process(vehicle_id, payload)
            except Exception as exc:  # noqa: BLE001
                # Unexpected: a bug, or an infrastructure failure.  Full
                # traceback, drop the message, keep the consumer alive.  See the
                # module docstring for why dropping beats retrying here.
                self.stats["ERROR"] += 1
                logger.error(
                    "telemetry processing failed",
                    extra={"mqtt_topic": message.topic},
                    exc_info=exc,
                )
                return IngestionStatus.INVALID

    async def _process(
        self, vehicle_id: uuid.UUID, payload: dict
    ) -> IngestionStatus:
        # --- the transaction ------------------------------------------------
        async with session_scope() as session:
            deviation_service = DeviationService(
                DeviationRepository(session),
                RouteRepository(session),
                self._settings,
                self._geometry_cache,
            )
            alert_service = AlertService(
                AlertRepository(session),
                UserRepository(session),
                self._redis,
                self._settings,
            )
            telemetry_service = TelemetryService(
                VehicleRepository(session),
                TripRepository(session),
                TelemetryRepository(session),
                deviation_service,
                alert_service,
                self._settings,
            )
            result = await telemetry_service.ingest(
                topic_vehicle_id=vehicle_id, payload=payload
            )
        # --- committed; effects are now safe to perform --------------------

        self.stats[result.status.value] += 1

        if result.status is IngestionStatus.STORED:
            with log_context(
                trip_id=str(result.trip_id),
                organization_id=str(result.organization_id),
            ):
                logger.debug(
                    "telemetry stored",
                    extra={
                        "message_id": str(result.reading.message_id)
                        if result.reading
                        else None,
                        "off_route": result.off_route,
                        "route_distance_meters": (
                            round(result.route_distance_meters, 1)
                            if result.route_distance_meters is not None
                            else None
                        ),
                    },
                )
                await self._perform_effects(result)

        elif result.status is IngestionStatus.INVALID:
            logger.info(
                "telemetry rejected as invalid",
                extra={"reason": result.reason},
            )
        else:
            logger.debug(
                "telemetry not persisted",
                extra={"ingestion_status": result.status.value, "reason": result.reason},
            )

        return result.status

    async def _perform_effects(self, result) -> None:  # noqa: ANN001
        """Publish live events and enqueue emails.

        Neither is allowed to fail the message: the durable write already
        happened.  ``LiveEventBus.publish`` swallows Redis errors internally, and
        ``EmailQueue.enqueue`` returns ``None`` rather than raising.
        """
        organization_id = result.organization_id
        for event in result.effects.live_events:
            await self._live_bus.publish(organization_id, event)
        for job in result.effects.email_jobs:
            stream_id = await self._email_queue.enqueue(job)
            if stream_id is None:
                logger.error(
                    "alert email could not be queued; alert remains PENDING",
                    extra={"alert_id": str(job.alert_id)},
                )

    def _vehicle_id_from_topic(self, topic: str) -> uuid.UUID | None:
        """Extract the vehicle id from ``<prefix>/telemetry/<uuid>``.

        The id is treated as an *untrusted hint*: it is only used to look up a
        row, and the organization comes from that row.  A malformed segment is
        dropped here rather than being passed on as a string that some later
        query might interpolate.
        """
        expected_prefix = f"{self._settings.MQTT_TOPIC_PREFIX}/telemetry/"
        if not topic.startswith(expected_prefix):
            return None
        candidate = topic[len(expected_prefix) :]
        try:
            return uuid.UUID(candidate)
        except ValueError:
            return None

    def stats_snapshot(self) -> dict[str, int]:
        return dict(self.stats)
