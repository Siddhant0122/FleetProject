"""Telemetry ingestion: the trip gate, idempotency, and the write transaction.

One transaction per message
---------------------------
Everything a single reading causes commits together:

  1. INSERT the reading                       (ON CONFLICT DO NOTHING)
  2. UPDATE the trip roll-ups                 (count, distance, max deviation)
  3. UPDATE the vehicle presence cache        (last_seen_at, last position)
  4. INSERT / widen / resolve a deviation episode
  5. INSERT an alert row, if a deviation just opened

Committing (1) without (2) would make the trip's telemetry count wrong forever
— there is no reconciliation job, and adding one would be a worse design than
making the write atomic.  Committing (4) without (1) would record a deviation
against a reading that does not exist.  Committing (5) without (4) would produce
an alert pointing at a missing episode.  So: one transaction, owned by the
caller (the MQTT processor or a test), never committed here.

The trip gate
-------------
Step (0), before anything is written: resolve the vehicle's **RUNNING** trip.
No running trip means nothing is persisted — the message is counted and dropped.
Because ``telemetry_readings.trip_id`` is ``NOT NULL`` with a foreign key, there
is literally no representation for a reading outside a trip, so "nothing before
start, nothing after stop" is guaranteed by the schema and not only by this
check.

This is expected traffic, not an error: the simulator (and a real device) keeps
publishing between trips.  It is logged at DEBUG and counted, never retried and
never escalated.

Effects are deferred
--------------------
Redis publishes and email enqueues are returned in ``IngestionResult.effects``
for the caller to perform after commit.  See ``AlertService`` for why the order
matters (a rolled-back transaction must not produce a customer email).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping

from app.core.config import Settings
from app.core.exceptions import TelemetryValidationError
from app.core.logging import get_logger
from app.domain.routes.geometry import haversine_meters
from app.domain.telemetry.reading import TelemetryReading, build_reading
from app.repositories.telemetry_repository import TelemetryRepository
from app.repositories.trip_repository import TripRepository
from app.repositories.vehicle_repository import VehicleRepository
from app.services.alert_service import AlertEffects, AlertService
from app.services.deviation_service import DeviationService

logger = get_logger(__name__)

#: Discard a distance delta implying a speed above this.  A GPS glitch that
#: teleports a vehicle 400 km would otherwise permanently corrupt the trip's
#: odometer, and unlike a wrong position (which the next reading corrects) an
#: accumulated distance is never revisited.  The reading itself is still stored;
#: only its contribution to the total is dropped.
MAX_PLAUSIBLE_SPEED_KPH = 300.0


class IngestionStatus(str, Enum):
    STORED = "STORED"
    DUPLICATE = "DUPLICATE"
    """Already persisted — MQTT redelivery.  Success, not failure."""
    NO_ACTIVE_TRIP = "NO_ACTIVE_TRIP"
    """The trip gate rejected it.  Normal between trips."""
    UNKNOWN_VEHICLE = "UNKNOWN_VEHICLE"
    INACTIVE_VEHICLE = "INACTIVE_VEHICLE"
    INVALID = "INVALID"
    """Malformed or physically impossible payload.  Permanent; do not retry."""


@dataclass
class IngestionResult:
    status: IngestionStatus
    reading: TelemetryReading | None = None
    trip_id: uuid.UUID | None = None
    organization_id: uuid.UUID | None = None
    route_distance_meters: float | None = None
    off_route: bool = False
    effects: AlertEffects = field(default_factory=AlertEffects)
    reason: str | None = None

    @property
    def persisted(self) -> bool:
        return self.status is IngestionStatus.STORED


class TelemetryService:
    def __init__(
        self,
        vehicles: VehicleRepository,
        trips: TripRepository,
        telemetry: TelemetryRepository,
        deviation_service: DeviationService,
        alert_service: AlertService,
        settings: Settings,
    ) -> None:
        self._vehicles = vehicles
        self._trips = trips
        self._telemetry = telemetry
        self._deviations = deviation_service
        self._alerts = alert_service
        self._settings = settings

    async def ingest(
        self,
        *,
        topic_vehicle_id: uuid.UUID,
        payload: Mapping[str, Any],
        now: datetime | None = None,
    ) -> IngestionResult:
        """Process one MQTT telemetry message."""
        now = now or datetime.now(timezone.utc)

        # --- validate (untrusted input; see domain/telemetry/reading.py) ----
        try:
            reading = build_reading(
                payload,
                topic_vehicle_id=topic_vehicle_id,
                max_clock_skew_seconds=self._settings.TELEMETRY_MAX_CLOCK_SKEW_SECONDS,
                max_age_seconds=self._settings.TELEMETRY_MAX_AGE_SECONDS,
                now=now,
            )
        except TelemetryValidationError as exc:
            return IngestionResult(
                status=IngestionStatus.INVALID, reason=str(exc.message)
            )

        # --- resolve the tenant from the database, never from the payload ---
        vehicle = await self._vehicles.get_for_ingestion(topic_vehicle_id)
        if vehicle is None:
            return IngestionResult(
                status=IngestionStatus.UNKNOWN_VEHICLE,
                reason="no vehicle with this id",
            )
        if not vehicle.is_active:
            return IngestionResult(
                status=IngestionStatus.INACTIVE_VEHICLE,
                reason="vehicle is deactivated",
                organization_id=vehicle.organization_id,
            )

        # --- the trip gate --------------------------------------------------
        trip = await self._trips.get_active_with_route(vehicle.id)
        if trip is None:
            # Presence is still updated: a device that is reporting is online,
            # whether or not a trip is in progress.  Conflating "reachable" with
            # "on a trip" would show an idle-but-healthy fleet as offline.
            await self._vehicles.touch_presence(
                vehicle.id,
                seen_at=reading.recorded_at,
                latitude=reading.latitude,
                longitude=reading.longitude,
            )
            return IngestionResult(
                status=IngestionStatus.NO_ACTIVE_TRIP,
                organization_id=vehicle.organization_id,
                reason="no running trip for this vehicle",
            )

        if not trip.status_enum.accepts_telemetry:
            # Defensive: get_active_with_route already filters on RUNNING.  Kept
            # so that the gate is expressed against the state machine, which is
            # the thing that defines the rule.
            return IngestionResult(
                status=IngestionStatus.NO_ACTIVE_TRIP,
                organization_id=vehicle.organization_id,
                reason=f"trip is {trip.status}",
            )

        # --- deviation evaluation (before the insert, so the distance can be
        #     stored on the row itself) ---------------------------------------
        outcome = await self._deviations.evaluate_reading(trip, reading, now=now)

        # --- distance delta, computed BEFORE the insert --------------------
        #
        # Order matters and got this wrong once. ``get_last_for_trip`` returns the
        # newest row by ``recorded_at``; run after the insert it returns *this*
        # reading, so elapsed time was always zero and the guard returned 0.0.
        # The result was a trip odometer permanently stuck at 0 -- invisible in
        # tests that only asserted "distance > 0 after several readings" would
        # have caught it, but nothing did until real data was inspected.
        #
        # Computing it first costs one extra query on a duplicate message (the
        # value is then discarded), which is the right trade for an accumulator
        # that no later reading can repair.
        distance_delta = await self._distance_delta(trip.id, reading)

        # --- (1) idempotent insert -----------------------------------------
        inserted = await self._telemetry.insert_idempotent(
            reading,
            organization_id=vehicle.organization_id,
            trip_id=trip.id,
            route_distance_meters=outcome.distance_meters,
        )
        if not inserted:
            # A redelivery.  Returning early is the whole point of the boolean:
            # re-running the roll-ups would double-count, and re-running the
            # alert path could email twice for one deviation.
            logger.debug(
                "duplicate telemetry message ignored",
                extra={
                    "vehicle_id": str(vehicle.id),
                    "trip_id": str(trip.id),
                    "message_id": str(reading.message_id),
                },
            )
            return IngestionResult(
                status=IngestionStatus.DUPLICATE,
                reading=reading,
                trip_id=trip.id,
                organization_id=vehicle.organization_id,
                route_distance_meters=outcome.distance_meters,
                off_route=outcome.off_route,
            )

        # --- (2) trip roll-ups ---------------------------------------------
        await self._trips.apply_telemetry_rollup(
            trip.id,
            distance_delta_meters=distance_delta,
            deviation_distance_meters=outcome.distance_meters,
        )

        # --- (3) presence cache --------------------------------------------
        await self._vehicles.touch_presence(
            vehicle.id,
            seen_at=reading.recorded_at,
            latitude=reading.latitude,
            longitude=reading.longitude,
        )

        # --- (4)/(5) alerts -------------------------------------------------
        effects = AlertEffects()
        if outcome.should_alert and outcome.opened_deviation is not None:
            await self._trips.increment_deviation_count(trip.id)
            organization_name = (
                vehicle.organization.name if vehicle.organization else "your fleet"
            )
            _, alert_effects = await self._alerts.raise_route_deviation(
                deviation=outcome.opened_deviation,
                trip=trip,
                vehicle=vehicle,
                organization_name=organization_name,
                now=now,
            )
            effects.extend(alert_effects)
        elif outcome.episode_closed and outcome.closed_deviation_id is not None:
            _, return_effects = await self._alerts.record_route_return(
                trip=trip,
                vehicle=vehicle,
                deviation_id=outcome.closed_deviation_id,
                now=now,
            )
            effects.extend(return_effects)

        # --- the live event -------------------------------------------------
        effects.live_events.insert(
            0,
            {
                "type": "telemetry",
                "organization_id": str(vehicle.organization_id),
                "vehicle_id": str(vehicle.id),
                "trip_id": str(trip.id),
                "message_id": str(reading.message_id),
                "latitude": reading.latitude,
                "longitude": reading.longitude,
                "temperature_c": reading.temperature_c,
                "humidity_pct": reading.humidity_pct,
                "dew_point_c": reading.dew_point_c,
                "elevation_m": reading.elevation_m,
                "route_distance_meters": (
                    round(outcome.distance_meters, 1)
                    if outcome.distance_meters is not None
                    else None
                ),
                "off_route": outcome.off_route,
                "recorded_at": reading.recorded_at.isoformat(),
            },
        )

        return IngestionResult(
            status=IngestionStatus.STORED,
            reading=reading,
            trip_id=trip.id,
            organization_id=vehicle.organization_id,
            route_distance_meters=outcome.distance_meters,
            off_route=outcome.off_route,
            effects=effects,
        )

    # ------------------------------------------------------------------ #
    async def _distance_delta(
        self, trip_id: uuid.UUID, reading: TelemetryReading
    ) -> float:
        """Metres travelled since the previous reading of this trip.

        Two guards, both there because odometer error is cumulative and
        irreversible:

        * out-of-order readings contribute nothing (a late message would
          otherwise add a spurious backwards leg);
        * an implausible speed contributes nothing (a GPS glitch would otherwise
          add hundreds of kilometres that no later reading can undo).
        """
        previous = await self._telemetry.get_last_for_trip(trip_id)
        if previous is None:
            return 0.0

        previous_at = previous.recorded_at
        if previous_at.tzinfo is None:
            previous_at = previous_at.replace(tzinfo=timezone.utc)
        elapsed = (reading.recorded_at - previous_at).total_seconds()
        if elapsed <= 0:
            return 0.0

        distance = haversine_meters(
            (previous.longitude, previous.latitude), reading.coordinate
        )
        implied_kph = (distance / elapsed) * 3.6
        if implied_kph > MAX_PLAUSIBLE_SPEED_KPH:
            logger.warning(
                "discarding implausible distance delta",
                extra={
                    "trip_id": str(trip_id),
                    "implied_kph": round(implied_kph, 1),
                    "distance_meters": round(distance, 1),
                },
            )
            return 0.0
        return distance
