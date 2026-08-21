"""Vehicle management and presence projection."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy.exc import IntegrityError

from app.core.config import Settings
from app.core.exceptions import ResourceConflictError, TenantAccessError
from app.core.logging import get_logger
from app.domain.organizations.tenant import TenantScope
from app.domain.users.principal import Principal
from app.domain.users.roles import Permission
from app.domain.vehicles.presence import (
    PresenceState,
    evaluate_presence,
    seconds_since_seen,
)
from app.models.vehicle import Vehicle
from app.repositories.base import Page
from app.repositories.trip_repository import TripRepository
from app.repositories.vehicle_repository import VehicleRepository

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class VehicleView:
    """A vehicle plus the values derived at read time.

    Presence and the active-trip id are not columns on ``vehicles`` — presence
    because a stored boolean cannot stay truthful (see
    ``domain/vehicles/presence.py``), and the trip id because it is owned by the
    trips table and duplicating it invites the two to disagree.  Bundling them
    into one view object keeps the derivation in the service rather than in the
    route, so every endpoint that returns a vehicle derives them identically.
    """

    vehicle: Vehicle
    presence: PresenceState
    seconds_since_seen: float | None
    active_trip_id: uuid.UUID | None
    telemetry_topic: str


class VehicleService:
    def __init__(
        self,
        vehicles: VehicleRepository,
        trips: TripRepository,
        settings: Settings,
    ) -> None:
        self._vehicles = vehicles
        self._trips = trips
        self._settings = settings

    # ------------------------------------------------------------------ #
    # Writes
    # ------------------------------------------------------------------ #
    async def create(
        self,
        *,
        principal: Principal,
        scope: TenantScope,
        organization_id: uuid.UUID,
        device_code: str,
        name: str,
        make: str | None,
        model: str | None,
        license_plate: str | None,
    ) -> Vehicle:
        principal.require(Permission.MANAGE_VEHICLES)
        scope.require_allows(organization_id)

        vehicle = Vehicle(
            organization_id=organization_id,
            device_code=device_code.strip().upper(),
            name=name.strip(),
            make=make,
            model=model,
            license_plate=license_plate,
        )
        self._vehicles.add(vehicle)
        try:
            await self._vehicles.flush()
        except IntegrityError as exc:
            if "uq_vehicles_org_device_code" in str(getattr(exc, "orig", exc)):
                raise ResourceConflictError(
                    f"A vehicle with device code '{device_code}' already exists "
                    "in this organization."
                ) from exc
            raise

        logger.info(
            "vehicle created",
            extra={
                "vehicle_id": str(vehicle.id),
                "organization_id": str(organization_id),
                "device_code": vehicle.device_code,
            },
        )
        return vehicle

    async def update(
        self,
        *,
        principal: Principal,
        scope: TenantScope,
        vehicle_id: uuid.UUID,
        name: str | None,
        make: str | None,
        model: str | None,
        license_plate: str | None,
        is_active: bool | None,
    ) -> Vehicle:
        principal.require(Permission.MANAGE_VEHICLES)

        vehicle = await self._vehicles.get_in_scope(vehicle_id, scope)
        if vehicle is None:
            raise TenantAccessError("Vehicle not found.")

        if name is not None:
            vehicle.name = name.strip()
        if make is not None:
            vehicle.make = make
        if model is not None:
            vehicle.model = model
        if license_plate is not None:
            vehicle.license_plate = license_plate
        if is_active is not None:
            # Deactivation does not stop a running trip. Doing so implicitly
            # would be a surprising side effect on a PATCH of unrelated fields;
            # the operator stops the trip explicitly. The ingestion path does
            # reject telemetry from an inactive vehicle, so the trip simply
            # stops accumulating data — visible, and reversible.
            vehicle.is_active = is_active

        return vehicle

    # ------------------------------------------------------------------ #
    # Reads (presence projection)
    # ------------------------------------------------------------------ #
    async def get_view(
        self, *, scope: TenantScope, vehicle_id: uuid.UUID, now: datetime | None = None
    ) -> VehicleView:
        vehicle = await self._vehicles.get_in_scope(vehicle_id, scope)
        if vehicle is None:
            raise TenantAccessError("Vehicle not found.")
        active = await self._trips.get_active_for_vehicle(vehicle.id)
        return self._to_view(vehicle, active.id if active else None, now)

    async def list_views(
        self,
        *,
        scope: TenantScope,
        limit: int,
        offset: int,
        search: str | None,
        include_inactive: bool,
        now: datetime | None = None,
    ) -> tuple[Page[Vehicle], list[VehicleView]]:
        page = await self._vehicles.list_in_scope(
            scope,
            limit=limit,
            offset=offset,
            search=search,
            include_inactive=include_inactive,
        )
        active_by_vehicle = await self._active_trip_map(scope)
        views = [
            self._to_view(vehicle, active_by_vehicle.get(vehicle.id), now)
            for vehicle in page.items
        ]
        return page, views

    async def fleet_snapshot(
        self, *, scope: TenantScope, now: datetime | None = None
    ) -> list[VehicleView]:
        """The live map's initial state.

        Snapshot-then-stream: the client fetches this once, then applies
        WebSocket deltas.  Without it the map is empty until every vehicle
        happens to publish — up to a full heartbeat interval of an apparently
        broken dashboard — and the alternative fix (polling) is exactly what the
        brief rules out.
        """
        vehicles = await self._vehicles.list_all_in_scope(scope)
        active_by_vehicle = await self._active_trip_map(scope)
        return [
            self._to_view(vehicle, active_by_vehicle.get(vehicle.id), now)
            for vehicle in vehicles
        ]

    async def _active_trip_map(self, scope: TenantScope) -> dict[uuid.UUID, uuid.UUID]:
        """One query for all running trips in scope, keyed by vehicle.

        The obvious implementation asks "does this vehicle have an active trip?"
        per vehicle — a 200-vehicle fleet page becomes 201 queries.  The partial
        index ``ix_trips_organization_id_status`` makes the single grouped read
        cheap, and the map lookup is free.
        """
        trips = await self._trips.list_active_in_scope(scope)
        return {trip.vehicle_id: trip.id for trip in trips}

    def _to_view(
        self,
        vehicle: Vehicle,
        active_trip_id: uuid.UUID | None,
        now: datetime | None,
    ) -> VehicleView:
        now = now or datetime.now(timezone.utc)
        return VehicleView(
            vehicle=vehicle,
            presence=evaluate_presence(
                vehicle.last_seen_at,
                self._settings.VEHICLE_OFFLINE_THRESHOLD_SECONDS,
                now=now,
            ),
            seconds_since_seen=seconds_since_seen(vehicle.last_seen_at, now=now),
            active_trip_id=active_trip_id,
            telemetry_topic=self._settings.mqtt_telemetry_topic(str(vehicle.id)),
        )
