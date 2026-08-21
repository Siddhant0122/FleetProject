"""Route-deviation detection on the ingestion path.

Responsibility: given a telemetry reading and its trip, decide whether the
vehicle is off route and maintain the durable deviation *episode* record.  It
does not send anything — raising the alert is ``AlertService``'s job — because
"is this vehicle off route" and "who should be told, and have we told them
already" are different concerns with different failure modes.

Where the state machine's state lives
-------------------------------------
In PostgreSQL: an open ``route_deviations`` row means DEVIATED, its absence
means ON_ROUTE.  Not in worker memory, and not in Redis.  Consequences:

* a worker restart resumes with the correct state instead of re-alerting on a
  deviation it already reported;
* several concurrent processors handling the same trip agree, because they read
  the same row;
* the operator-visible history and the state machine's state are the same
  record, so they cannot disagree.

Redis holds only the email *cooldown*, which is a rate control rather than
state — losing it causes at most one extra email, never a wrong decision.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy.exc import IntegrityError

from app.core.config import Settings
from app.core.logging import get_logger
from app.domain.routes.deviation import (
    DeviationAction,
    DeviationDecision,
    DeviationState,
    evaluate,
)
from app.domain.routes.geometry import RouteGeometry
from app.domain.telemetry.reading import TelemetryReading
from app.models.route_deviation import RouteDeviation
from app.models.trip import Trip
from app.repositories.deviation_repository import DeviationRepository
from app.repositories.route_repository import RouteRepository

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class DeviationOutcome:
    """What the deviation evaluation concluded for one reading."""

    #: ``None`` when the trip has no planned route (deviation is not applicable).
    distance_meters: float | None
    off_route: bool
    decision: DeviationDecision | None
    #: Set when an episode was just opened — the trigger for an alert.
    opened_deviation: RouteDeviation | None = None
    #: Set when an episode was just closed.
    closed_deviation_id: uuid.UUID | None = None

    @property
    def should_alert(self) -> bool:
        return self.opened_deviation is not None

    @property
    def episode_closed(self) -> bool:
        return self.closed_deviation_id is not None

    @classmethod
    def not_applicable(cls) -> "DeviationOutcome":
        return cls(distance_meters=None, off_route=False, decision=None)


class RouteGeometryCache:
    """Process-local cache of parsed route geometry.

    Without it, every telemetry message would deserialise a JSONB array of up to
    20 000 coordinates and rebuild a ``RouteGeometry`` — at 100 000 vehicles
    publishing every 2 seconds that is the dominant cost of the entire pipeline,
    and it is pure waste because route geometry does not change.

    Cache invalidation is trivial here because routes are effectively immutable:
    the API exposes no geometry update (a changed route is a new route), so the
    key is the route id plus ``updated_at`` as a cheap guard against a route
    edited by some future code path or by hand in the database.

    Bounded with simple FIFO eviction: an LRU would be marginally better and the
    difference is not measurable for a working set of a few hundred routes.
    """

    def __init__(self, max_entries: int = 256) -> None:
        self._entries: dict[tuple[uuid.UUID, datetime], RouteGeometry] = {}
        self._max_entries = max_entries

    def get(self, route_id: uuid.UUID, updated_at: datetime) -> RouteGeometry | None:
        return self._entries.get((route_id, updated_at))

    def put(
        self, route_id: uuid.UUID, updated_at: datetime, geometry: RouteGeometry
    ) -> None:
        if len(self._entries) >= self._max_entries:
            # Drop the oldest inserted key (dicts preserve insertion order).
            self._entries.pop(next(iter(self._entries)))
        self._entries[(route_id, updated_at)] = geometry

    def clear(self) -> None:
        self._entries.clear()


class DeviationService:
    def __init__(
        self,
        deviations: DeviationRepository,
        routes: RouteRepository,
        settings: Settings,
        geometry_cache: RouteGeometryCache | None = None,
    ) -> None:
        self._deviations = deviations
        self._routes = routes
        self._settings = settings
        # Shared across requests/messages when supplied by the worker, so the
        # cache actually accumulates.  A per-call cache would never hit.
        self._cache = geometry_cache or RouteGeometryCache()

    async def evaluate_reading(
        self, trip: Trip, reading: TelemetryReading, *, now: datetime
    ) -> DeviationOutcome:
        """Evaluate one reading against the trip's planned route."""
        if trip.planned_route_id is None:
            return DeviationOutcome.not_applicable()

        geometry = await self._load_geometry(trip)
        if geometry is None:
            return DeviationOutcome.not_applicable()

        threshold = self._settings.DEVIATION_THRESHOLD_METERS

        # The exact distance is always computed, even when the point is far
        # outside the route's bounding box.  A bbox pre-filter would let us skip
        # the segment walk for obviously-distant points, but the distance itself
        # is needed regardless — it is stored on the reading and used to widen
        # the episode's max — so there is nothing to skip.  At 20 000 segments
        # this is ~2 ms; if it ever matters, the fix is to search near the
        # previously matched segment index rather than to guess from a bbox.
        distance = geometry.distance_to_route_meters(reading.coordinate)

        open_episode = await self._deviations.get_open_for_trip(trip.id)
        previous_state = (
            DeviationState.DEVIATED if open_episode else DeviationState.ON_ROUTE
        )

        decision = evaluate(
            distance_meters=distance,
            previous_state=previous_state,
            threshold_meters=threshold,
            clear_hysteresis_meters=self._settings.DEVIATION_CLEAR_HYSTERESIS_METERS,
        )

        if decision.action is DeviationAction.OPEN:
            episode = await self._open_episode(trip, reading, distance, threshold, now)
            if episode is None:
                # A concurrent processor opened it first.  Downgrade to
                # CONTINUE: the deviation is real and recorded, but *this*
                # reading is not the one that discovered it, so it must not
                # produce a second alert.
                return DeviationOutcome(
                    distance_meters=distance,
                    off_route=True,
                    decision=decision,
                )
            return DeviationOutcome(
                distance_meters=distance,
                off_route=True,
                decision=decision,
                opened_deviation=episode,
            )

        if decision.action is DeviationAction.CONTINUE and open_episode is not None:
            await self._deviations.widen(open_episode.id, distance)
            return DeviationOutcome(
                distance_meters=distance, off_route=True, decision=decision
            )

        if decision.action is DeviationAction.CLOSE and open_episode is not None:
            closed = await self._deviations.resolve(open_episode.id, now)
            logger.info(
                "route deviation resolved" if closed else "deviation already resolved",
                extra={
                    "trip_id": str(trip.id),
                    "vehicle_id": str(trip.vehicle_id),
                    "route_deviation_id": str(open_episode.id),
                    "distance_meters": round(distance, 1),
                },
            )
            return DeviationOutcome(
                distance_meters=distance,
                off_route=False,
                decision=decision,
                closed_deviation_id=open_episode.id if closed else None,
            )

        return DeviationOutcome(
            distance_meters=distance,
            off_route=decision.is_off_route,
            decision=decision,
        )

    # ------------------------------------------------------------------ #
    async def _open_episode(
        self,
        trip: Trip,
        reading: TelemetryReading,
        distance: float,
        threshold: float,
        now: datetime,
    ) -> RouteDeviation | None:
        """Insert a deviation episode.  ``None`` means one already existed.

        The ``IntegrityError`` path is the partial unique index
        ``uq_route_deviations_one_open_per_trip`` doing its job under concurrent
        processing — the same pattern as one-active-trip-per-vehicle, and for the
        same reason: a check-then-insert cannot be made safe in application code.
        """
        episode = RouteDeviation(
            organization_id=trip.organization_id,
            trip_id=trip.id,
            vehicle_id=trip.vehicle_id,
            planned_route_id=trip.planned_route_id,
            detected_at=now,
            threshold_meters=threshold,
            detected_distance_meters=distance,
            max_distance_meters=distance,
            detected_latitude=reading.latitude,
            detected_longitude=reading.longitude,
        )
        self._deviations.add(episode)
        try:
            # Nested savepoint: a unique violation here must not poison the
            # surrounding transaction, because the telemetry insert in the same
            # transaction is still valid and must commit.  Without the
            # savepoint, PostgreSQL aborts the whole transaction on the failed
            # statement and we would lose the reading as well as the episode.
            async with self._deviations.session.begin_nested():
                await self._deviations.flush()
        except IntegrityError:
            logger.info(
                "concurrent deviation episode detected; not alerting twice",
                extra={"trip_id": str(trip.id)},
            )
            return None

        logger.info(
            "route deviation opened",
            extra={
                "trip_id": str(trip.id),
                "vehicle_id": str(trip.vehicle_id),
                "organization_id": str(trip.organization_id),
                "route_deviation_id": str(episode.id),
                "distance_meters": round(distance, 1),
                "threshold_meters": threshold,
            },
        )
        return episode

    async def _load_geometry(self, trip: Trip) -> RouteGeometry | None:
        route_id = trip.planned_route_id
        if route_id is None:
            return None

        route = trip.planned_route
        if route is None:
            route = await self._routes.get_for_processing(route_id)
        if route is None:
            # Route deleted while a trip referenced it (FK is SET NULL, so this
            # is a narrow window).  Deviation detection simply stops; the trip
            # continues and telemetry is still recorded.
            logger.warning(
                "planned route missing for running trip",
                extra={"trip_id": str(trip.id), "planned_route_id": str(route_id)},
            )
            return None

        # Defence in depth: even though the route id came from the trip row, a
        # mis-linked route must not leak another tenant's geometry into this
        # tenant's deviation calculation.
        if route.organization_id != trip.organization_id:
            logger.error(
                "route/trip organization mismatch; refusing to use route",
                extra={
                    "trip_id": str(trip.id),
                    "planned_route_id": str(route_id),
                    "organization_id": str(trip.organization_id),
                },
            )
            return None

        cached = self._cache.get(route.id, route.updated_at)
        if cached is not None:
            return cached

        try:
            geometry = route.to_geometry()
        except ValueError as exc:
            logger.error(
                "stored route geometry is invalid",
                extra={"planned_route_id": str(route.id), "error": str(exc)},
            )
            return None

        self._cache.put(route.id, route.updated_at, geometry)
        return geometry
