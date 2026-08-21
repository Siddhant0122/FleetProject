"""Repository abstractions that services depend on (Dependency Inversion).

An honest scoping decision
--------------------------
Mechanically mirroring all eight repositories as ``Protocol`` classes would
double the surface for no benefit: half of them are thin, and a duplicated
signature that nothing enforces is a place for drift, not an abstraction.

Protocols are defined here for the repositories whose *services carry real
logic* — trips (state machine + concurrency), telemetry (idempotency + rollups),
deviations (state machine) — because those are the services worth unit-testing
against in-memory fakes, and the Protocol is what makes that substitution
type-safe.  ``tests/unit/test_trip_service.py`` drives ``TripService`` entirely
through these interfaces with no database at all, which is the payoff.

The remaining repositories (organization, user, route, alert) are consumed
concretely.  They are used by services that are exercised through integration
tests against a real PostgreSQL anyway, so a fake would be testing the fake.

Conformance is asserted in ``tests/unit/test_repository_conformance.py``:
Protocols are structural, so nothing at runtime would otherwise catch a concrete
class drifting away from the interface it is supposed to satisfy.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Protocol, Sequence

from app.domain.organizations.tenant import TenantScope
from app.domain.telemetry.reading import TelemetryReading
from app.domain.trips.state_machine import TripStatus
from app.models.route_deviation import RouteDeviation
from app.models.trip import Trip
from app.models.vehicle import Vehicle


class VehicleReader(Protocol):
    """The subset of vehicle access that trip/telemetry services need.

    Deliberately narrow (Interface Segregation): ``TripService`` needs to lock a
    vehicle and read it in scope.  It has no business seeing the fleet-listing
    or presence-update methods, so it does not depend on them, and a fake in a
    unit test only has to implement two methods.
    """

    async def get_in_scope(
        self, vehicle_id: uuid.UUID, scope: TenantScope
    ) -> Vehicle | None: ...

    async def lock_for_update(self, vehicle_id: uuid.UUID) -> Vehicle | None: ...


class TripWriter(Protocol):
    """Trip lifecycle operations used by ``TripService``."""

    async def get_in_scope(
        self, trip_id: uuid.UUID, scope: TenantScope
    ) -> Trip | None: ...

    async def get_active_for_vehicle(self, vehicle_id: uuid.UUID) -> Trip | None: ...

    def add(self, trip: Trip) -> Trip: ...

    async def flush(self) -> None: ...

    async def transition(
        self,
        trip_id: uuid.UUID,
        *,
        expected_status: TripStatus,
        new_status: TripStatus,
        started_at: datetime | None = None,
        ended_at: datetime | None = None,
        actor_user_id: uuid.UUID | None = None,
    ) -> bool: ...


class TelemetryWriter(Protocol):
    """Ingestion-side telemetry access."""

    async def insert_idempotent(
        self,
        reading: TelemetryReading,
        *,
        organization_id: uuid.UUID,
        trip_id: uuid.UUID,
        route_distance_meters: float | None,
    ) -> bool: ...

    async def get_last_for_trip(self, trip_id: uuid.UUID): ...


class DeviationStore(Protocol):
    """Durable storage for the deviation state machine's state."""

    async def get_open_for_trip(self, trip_id: uuid.UUID) -> RouteDeviation | None: ...

    def add(self, deviation: RouteDeviation) -> RouteDeviation: ...

    async def flush(self) -> None: ...

    async def widen(self, deviation_id: uuid.UUID, distance_meters: float) -> None: ...

    async def resolve(
        self, deviation_id: uuid.UUID, resolved_at: datetime
    ) -> bool: ...


class TripRollupWriter(Protocol):
    """Counter maintenance on the trip row, used by the telemetry service."""

    async def apply_telemetry_rollup(
        self,
        trip_id: uuid.UUID,
        *,
        distance_delta_meters: float,
        deviation_distance_meters: float | None,
    ) -> None: ...

    async def increment_deviation_count(self, trip_id: uuid.UUID) -> None: ...


class PresenceWriter(Protocol):
    async def touch_presence(
        self,
        vehicle_id: uuid.UUID,
        *,
        seen_at: datetime,
        latitude: float,
        longitude: float,
    ) -> None: ...


class AlertRecipientReader(Protocol):
    """Who to email.  Kept separate from the full user repository so the alert
    service cannot reach user credentials or mutation methods.
    """

    async def list_alert_recipients(
        self, organization_id: uuid.UUID
    ) -> Sequence: ...
