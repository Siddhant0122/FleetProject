"""Trip lifecycle: transaction boundaries, concurrency control, state machine.

This is the service where correctness is hardest, so the reasoning is written
out in full.

=============================================================================
TRANSACTION BOUNDARY: start trip
=============================================================================
All of the following must happen atomically, or none of it:

  1. lock the vehicle row                 (SELECT ... FOR UPDATE)
  2. verify the vehicle belongs to the caller's organization
  3. verify the vehicle is active
  4. verify the planned route (if given) belongs to the same organization
  5. verify no RUNNING trip exists for the vehicle
  6. INSERT the trip with status = RUNNING

If (6) committed but (5) had been evaluated against stale data, the fleet has
two live trips for one truck and every subsequent telemetry reading is attached
to an arbitrary one of them.  If (6) succeeded and a later step failed, we would
have a phantom trip blocking the vehicle forever.

The boundary is owned by the request's unit of work (``core/database.py``), not
by this service — so a route that starts a trip *and* does something else still
gets one atomic operation.  This service assumes it is inside a transaction and
never commits.

=============================================================================
CONCURRENCY: application check vs database guarantee
=============================================================================
Step (5) is an *application-level check*.  On its own it is not sufficient:
under READ COMMITTED, two concurrent transactions both run the SELECT, both see
no RUNNING trip, and both INSERT.  Nothing in a snapshot read prevents the state
from changing before the write.  ``SELECT ... FOR UPDATE`` on the *trips* table
does not help either — you cannot lock a row that does not exist yet.

Two mechanisms are therefore used together, with different jobs:

* ``SELECT ... FOR UPDATE`` on the **vehicle** row (step 1) serialises
  concurrent starts for the same vehicle.  The vehicle row is the natural mutex
  for anything scoped to that vehicle, and it always exists.  Effect: the second
  request *waits*, then observes the first one's committed trip, and returns a
  clean 409 "already running".  This is about producing a good error, not about
  correctness.

* The **partial unique index** ``uq_trips_one_active_per_vehicle`` on
  ``trips (vehicle_id) WHERE status = 'RUNNING'`` is the correctness guarantee.
  It holds no matter how many API replicas run, whether the lock was taken, or
  whether some future code path forgets the check.  When it fires we catch
  ``IntegrityError`` and translate it to ``DuplicateActiveTripError``.

``tests/concurrency/test_concurrent_trip_start.py`` fires N simultaneous starts
against a real PostgreSQL and asserts exactly one 201 and exactly one RUNNING
row.  It also runs with the lock removed, to demonstrate that the index alone
still holds the invariant.

=============================================================================
IDEMPOTENCY
=============================================================================
*Stop* is naturally idempotent: the status transition is a compare-and-set
(``UPDATE ... WHERE status = 'RUNNING'``), so a duplicate stop changes zero rows
and cannot move an already-recorded ``ended_at``.  *Start* is structurally
idempotent because of the unique index.  An HTTP ``Idempotency-Key`` layers on
top (``services/idempotency.py``) so a client that lost the response gets the
original 201 rather than a 409 it has to interpret.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy.exc import IntegrityError

from app.core.exceptions import (
    AuthorizationError,
    DuplicateActiveTripError,
    InvalidTripStateError,
    ResourceNotFoundError,
    TenantAccessError,
)
from app.core.logging import get_logger
from app.domain.organizations.tenant import TenantScope
from app.domain.trips.state_machine import (
    TripStateError,
    TripStatus,
    TripTransition,
    next_state,
)
from app.domain.users.principal import Principal
from app.domain.users.roles import Permission
from app.models.trip import Trip
from app.repositories.deviation_repository import DeviationRepository
from app.repositories.route_repository import RouteRepository
from app.repositories.trip_repository import TripRepository
from app.repositories.vehicle_repository import VehicleRepository

logger = get_logger(__name__)


class TripService:
    """Trip lifecycle only.

    Note what is *not* here: telemetry persistence, deviation evaluation,
    notification, CSV export.  Those live in ``TelemetryService``,
    ``DeviationService``, ``AlertService`` and ``ExportService``.  A single
    ``TripService`` owning all of it is the god-object the brief warns about,
    and it has a concrete cost: the deviation logic would then be untestable
    without constructing a trip, and a change to CSV formatting would touch the
    class that guards the one-active-trip invariant.
    """

    def __init__(
        self,
        trips: TripRepository,
        vehicles: VehicleRepository,
        routes: RouteRepository,
        deviations: DeviationRepository,
    ) -> None:
        self._trips = trips
        self._vehicles = vehicles
        self._routes = routes
        self._deviations = deviations

    # ------------------------------------------------------------------ #
    # Start
    # ------------------------------------------------------------------ #
    async def start_trip(
        self,
        *,
        principal: Principal,
        scope: TenantScope,
        vehicle_id: uuid.UUID,
        planned_route_id: uuid.UUID | None,
        notes: str | None,
    ) -> Trip:
        """Create and start a trip.  See the module docstring for the boundary."""
        principal.require(Permission.OPERATE_TRIPS)

        # (1) Lock first.  Taking the lock before any validation is what makes
        # the whole sequence serial for this vehicle; validating first would
        # leave a window between the check and the lock.
        vehicle = await self._vehicles.lock_for_update(vehicle_id)
        if vehicle is None:
            raise ResourceNotFoundError("Vehicle not found.")

        # (2) Ownership.  The lock had to be taken by primary key, so tenant
        # scope is asserted here instead of in the WHERE clause.  Raises the
        # 404-shaped TenantAccessError so a foreign id is indistinguishable
        # from a non-existent one.
        scope.require_allows(vehicle.organization_id)

        # (3) An inactive vehicle is decommissioned; starting a trip on it would
        # produce telemetry for an asset the fleet believes is retired.
        if not vehicle.is_active:
            raise InvalidTripStateError(
                "This vehicle is deactivated and cannot start a trip."
            )

        # (4) Route ownership.  Checked against the *vehicle's* organization, not
        # the caller's scope: for a super admin the scope is unrestricted, so
        # only this comparison prevents attaching organization B's route to
        # organization A's trip.
        route_id = await self._validate_route(planned_route_id, vehicle.organization_id)

        # (5) Application-level check.  Not sufficient alone; see the docstring.
        existing = await self._trips.get_active_for_vehicle(vehicle_id)
        if existing is not None:
            raise DuplicateActiveTripError(
                "This vehicle already has a running trip.",
                details={"active_trip_id": str(existing.id)},
            )

        # (6) Insert, already RUNNING.
        now = datetime.now(timezone.utc)
        trip = Trip(
            organization_id=vehicle.organization_id,
            vehicle_id=vehicle_id,
            planned_route_id=route_id,
            status=TripStatus.RUNNING.value,
            started_at=now,
            started_by_user_id=principal.user_id,
            notes=notes,
        )
        self._trips.add(trip)

        try:
            await self._trips.flush()
        except IntegrityError as exc:
            # The database-level guarantee firing.  Reached when a concurrent
            # request committed between our check and our insert — possible
            # despite the row lock if the lock was released by a rollback, and
            # guaranteed to be caught here regardless.
            if self._is_active_trip_violation(exc):
                logger.info(
                    "duplicate active trip prevented by unique index",
                    extra={"vehicle_id": str(vehicle_id)},
                )
                raise DuplicateActiveTripError() from exc
            raise

        logger.info(
            "trip started",
            extra={
                "trip_id": str(trip.id),
                "vehicle_id": str(vehicle_id),
                "organization_id": str(vehicle.organization_id),
                "planned_route_id": str(route_id) if route_id else None,
            },
        )
        return trip

    async def create_pending_trip(
        self,
        *,
        principal: Principal,
        scope: TenantScope,
        vehicle_id: uuid.UUID,
        planned_route_id: uuid.UUID | None,
        notes: str | None,
    ) -> Trip:
        """Pre-create a trip in ``NOT_STARTED`` (dispatch planning ahead).

        No vehicle lock and no active-trip check: the partial unique index only
        constrains RUNNING rows, so any number of planned trips may coexist with
        a running one.  That is the correct semantic — a dispatcher assigning
        tomorrow's work must not be blocked by today's trip.
        """
        principal.require(Permission.OPERATE_TRIPS)

        vehicle = await self._vehicles.get_in_scope(vehicle_id, scope)
        if vehicle is None:
            raise TenantAccessError("Vehicle not found.")
        if not vehicle.is_active:
            raise InvalidTripStateError("This vehicle is deactivated.")

        route_id = await self._validate_route(planned_route_id, vehicle.organization_id)

        trip = Trip(
            organization_id=vehicle.organization_id,
            vehicle_id=vehicle_id,
            planned_route_id=route_id,
            status=TripStatus.NOT_STARTED.value,
            notes=notes,
        )
        self._trips.add(trip)
        await self._trips.flush()
        logger.info(
            "trip pre-created",
            extra={"trip_id": str(trip.id), "vehicle_id": str(vehicle_id)},
        )
        return trip

    async def start_pending_trip(
        self, *, principal: Principal, scope: TenantScope, trip_id: uuid.UUID
    ) -> Trip:
        """``NOT_STARTED -> RUNNING`` for an already-created trip.

        Same guarantees as ``start_trip``: the vehicle is locked, and the unique
        index rejects the transition if another trip for that vehicle is already
        running.  The state machine validates the transition itself, so a
        request to start an already-COMPLETED trip gets a precise 409 rather
        than a confusing unique-violation.
        """
        principal.require(Permission.OPERATE_TRIPS)

        trip = await self._trips.get_in_scope(trip_id, scope)
        if trip is None:
            raise TenantAccessError("Trip not found.")

        # Lock the vehicle before mutating trip state, in the same order as
        # start_trip.  Consistent lock ordering across code paths is what
        # prevents deadlocks between two operations touching the same rows.
        vehicle = await self._vehicles.lock_for_update(trip.vehicle_id)
        if vehicle is None:
            raise ResourceNotFoundError("Vehicle not found.")
        scope.require_allows(vehicle.organization_id)

        current = trip.status_enum
        try:
            target = next_state(current, TripTransition.START)
        except TripStateError as exc:
            raise InvalidTripStateError(str(exc)) from exc

        conflicting = await self._trips.get_active_for_vehicle(trip.vehicle_id)
        if conflicting is not None and conflicting.id != trip.id:
            raise DuplicateActiveTripError(
                details={"active_trip_id": str(conflicting.id)}
            )

        now = datetime.now(timezone.utc)
        changed = await self._trips.transition(
            trip.id,
            expected_status=current,
            new_status=target,
            started_at=now,
            actor_user_id=principal.user_id,
        )
        if not changed:
            # Compare-and-set lost: someone else moved this trip out of
            # NOT_STARTED between our read and our write.
            raise InvalidTripStateError(
                "The trip changed state concurrently; reload and retry."
            )

        try:
            await self._trips.flush()
        except IntegrityError as exc:
            if self._is_active_trip_violation(exc):
                raise DuplicateActiveTripError() from exc
            raise

        await self._refresh(trip)
        logger.info("pending trip started", extra={"trip_id": str(trip.id)})
        return trip

    # ------------------------------------------------------------------ #
    # Stop
    # ------------------------------------------------------------------ #
    async def stop_trip(
        self,
        *,
        principal: Principal,
        scope: TenantScope,
        vehicle_id: uuid.UUID,
        notes: str | None = None,
    ) -> Trip:
        """``RUNNING -> COMPLETED`` for a vehicle's active trip.

        Transaction boundary — these must be atomic:
          1. resolve and lock the vehicle
          2. compare-and-set the trip to COMPLETED with ``ended_at``
          3. resolve any open route-deviation episode

        (3) matters: stopping a trip while off-route would otherwise leave an
        unresolved deviation episode forever, and the partial unique index on
        ``route_deviations`` would then block any future episode for that trip.
        Committing (2) without (3) leaves that inconsistency permanently, so
        they share a transaction.

        After the transition the trip gate closes: ``accepts_telemetry`` is
        False for COMPLETED, so any reading still in flight from the device is
        rejected by ``TelemetryService`` and never persisted.  That is the
        "nothing recorded after trip stop" requirement, enforced by state rather
        than by timing.
        """
        principal.require(Permission.OPERATE_TRIPS)

        vehicle = await self._vehicles.lock_for_update(vehicle_id)
        if vehicle is None:
            raise ResourceNotFoundError("Vehicle not found.")
        scope.require_allows(vehicle.organization_id)

        trip = await self._trips.get_active_for_vehicle(vehicle_id)
        if trip is None:
            # Honest 409.  A retried stop whose response was lost is handled by
            # the Idempotency-Key layer, which replays the original 200 without
            # reaching this method.
            raise InvalidTripStateError(
                "This vehicle has no running trip to stop.",
                details={"vehicle_id": str(vehicle_id)},
            )

        return await self._complete(trip, principal=principal, notes=notes)

    async def stop_trip_by_id(
        self,
        *,
        principal: Principal,
        scope: TenantScope,
        trip_id: uuid.UUID,
        notes: str | None = None,
    ) -> tuple[Trip, bool]:
        """Stop a specific trip.  Returns ``(trip, was_already_stopped)``.

        Addressing the trip directly makes idempotency expressible without any
        Redis involvement: a second call finds it COMPLETED and returns it with
        the flag set, so a retrying client sees success rather than an error for
        work that is genuinely done.  Stopping a NOT_STARTED trip is still a
        real error and still raises.
        """
        principal.require(Permission.OPERATE_TRIPS)

        trip = await self._trips.get_in_scope(trip_id, scope)
        if trip is None:
            raise TenantAccessError("Trip not found.")

        if trip.status_enum is TripStatus.COMPLETED:
            return trip, True

        vehicle = await self._vehicles.lock_for_update(trip.vehicle_id)
        if vehicle is None:
            raise ResourceNotFoundError("Vehicle not found.")
        scope.require_allows(vehicle.organization_id)

        await self._refresh(trip)
        if trip.status_enum is TripStatus.COMPLETED:
            # Someone stopped it while we waited for the lock.  Idempotent.
            return trip, True

        completed = await self._complete(trip, principal=principal, notes=notes)
        return completed, False

    async def _complete(
        self, trip: Trip, *, principal: Principal, notes: str | None
    ) -> Trip:
        current = trip.status_enum
        try:
            target = next_state(current, TripTransition.STOP)
        except TripStateError as exc:
            raise InvalidTripStateError(str(exc)) from exc

        now = datetime.now(timezone.utc)
        changed = await self._trips.transition(
            trip.id,
            expected_status=current,
            new_status=target,
            ended_at=now,
            actor_user_id=principal.user_id,
        )
        if not changed:
            # Compare-and-set lost the race: another request already stopped
            # it.  Not an error and not a corruption — reload and return.
            await self._refresh(trip)
            logger.info(
                "concurrent stop detected; returning existing state",
                extra={"trip_id": str(trip.id), "trip_status": trip.status},
            )
            return trip

        if notes:
            trip.notes = notes

        resolved = await self._deviations.resolve_all_for_trip(trip.id, now)
        await self._trips.flush()
        await self._refresh(trip)

        logger.info(
            "trip stopped",
            extra={
                "trip_id": str(trip.id),
                "vehicle_id": str(trip.vehicle_id),
                "organization_id": str(trip.organization_id),
                "telemetry_count": trip.telemetry_count,
                "deviations_resolved": resolved,
            },
        )
        return trip

    # ------------------------------------------------------------------ #
    # Route assignment
    # ------------------------------------------------------------------ #
    async def assign_route(
        self,
        *,
        principal: Principal,
        scope: TenantScope,
        trip_id: uuid.UUID,
        planned_route_id: uuid.UUID,
    ) -> Trip:
        """Attach or change a trip's planned route.

        Permitted while NOT_STARTED or RUNNING — re-routing a truck mid-journey
        is a real operation.  Refused once terminal: rewriting a finished trip's
        plan would silently invalidate the deviation history already recorded
        against the old route.
        """
        principal.require(Permission.OPERATE_TRIPS)

        trip = await self._trips.get_in_scope(trip_id, scope)
        if trip is None:
            raise TenantAccessError("Trip not found.")
        if trip.status_enum.is_terminal:
            raise InvalidTripStateError(
                "Cannot change the planned route of a finished trip."
            )

        route_id = await self._validate_route(planned_route_id, trip.organization_id)
        trip.planned_route_id = route_id
        await self._trips.flush()
        logger.info(
            "trip route assigned",
            extra={"trip_id": str(trip.id), "planned_route_id": str(route_id)},
        )
        return trip

    # ------------------------------------------------------------------ #
    # Helpers
    # ------------------------------------------------------------------ #
    async def _validate_route(
        self, planned_route_id: uuid.UUID | None, organization_id: uuid.UUID
    ) -> uuid.UUID | None:
        if planned_route_id is None:
            return None
        route = await self._routes.get_in_scope(
            planned_route_id, TenantScope.for_organization(organization_id)
        )
        if route is None:
            # 404-shaped: a route id belonging to another tenant must not be
            # distinguishable from one that does not exist.
            raise TenantAccessError("Planned route not found.")
        return route.id

    async def _refresh(self, trip: Trip) -> None:
        """Re-read the row after a bulk UPDATE.

        ``TripRepository.transition`` issues a Core UPDATE, which the ORM
        identity map does not see.  Without this the returned object would still
        carry the pre-transition status and the API would report the old state.
        """
        await self._trips.session.refresh(trip)

    @staticmethod
    def _is_active_trip_violation(exc: IntegrityError) -> bool:
        """Distinguish the one-active-trip violation from other constraints.

        Matching on the constraint *name* rather than on "any IntegrityError":
        a foreign-key violation or a CHECK failure means something different and
        must not be reported to the client as "already running".
        """
        message = str(getattr(exc, "orig", exc))
        return "uq_trips_one_active_per_vehicle" in message

    @staticmethod
    def duration_seconds(trip: Trip, now: datetime | None = None) -> float | None:
        """Elapsed time; live for a RUNNING trip.

        Computed rather than stored: a stored duration on a running trip is
        wrong the instant it is written.
        """
        if trip.started_at is None:
            return None
        end = trip.ended_at or (now or datetime.now(timezone.utc))
        started = trip.started_at
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        return max(0.0, (end - started).total_seconds())
