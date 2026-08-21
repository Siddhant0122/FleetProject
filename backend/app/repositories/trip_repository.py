from __future__ import annotations

import uuid
from datetime import datetime
from typing import Sequence

from sqlalchemy import func, select, update
from sqlalchemy.orm import joinedload

from app.domain.organizations.tenant import TenantScope
from app.domain.trips.state_machine import ACTIVE_STATUSES, TripStatus
from app.models.trip import Trip
from app.repositories.base import Page, SqlAlchemyRepository


class TripRepository(SqlAlchemyRepository):
    # ------------------------------------------------------------------ #
    # Reads
    # ------------------------------------------------------------------ #
    async def get_in_scope(self, trip_id: uuid.UUID, scope: TenantScope) -> Trip | None:
        stmt = select(Trip).where(Trip.id == trip_id)
        stmt = scope.apply(stmt, Trip.organization_id)
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def get_in_scope_with_relations(
        self, trip_id: uuid.UUID, scope: TenantScope
    ) -> Trip | None:
        """Trip detail page: trip + vehicle + planned route in one round trip.

        ``joinedload`` rather than lazy access, because lazy loading inside an
        async session raises (there is no implicit IO), and because three
        sequential queries for one page view is waste we can see coming.
        """
        stmt = (
            select(Trip)
            .where(Trip.id == trip_id)
            .options(joinedload(Trip.vehicle), joinedload(Trip.planned_route))
        )
        stmt = scope.apply(stmt, Trip.organization_id)
        return (await self._session.execute(stmt)).unique().scalar_one_or_none()

    async def get_active_for_vehicle(self, vehicle_id: uuid.UUID) -> Trip | None:
        """The RUNNING trip of a vehicle, if any.

        Unscoped: called on the ingestion path where the tenant is derived from
        the vehicle, and by the trip service *after* it has already established
        that the caller owns the vehicle.  Backed by the partial index
        ``ix_trips_vehicle_id_running``, so this — the single hottest query in
        the system, once per telemetry message — is one index-only probe against
        an index that holds one entry per currently-moving vehicle.
        """
        stmt = select(Trip).where(
            Trip.vehicle_id == vehicle_id,
            Trip.status.in_([s.value for s in ACTIVE_STATUSES]),
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def get_active_with_route(self, vehicle_id: uuid.UUID) -> Trip | None:
        """As above, plus the planned route — the telemetry path needs both."""
        stmt = (
            select(Trip)
            .where(
                Trip.vehicle_id == vehicle_id,
                Trip.status == TripStatus.RUNNING.value,
            )
            .options(joinedload(Trip.planned_route))
        )
        return (await self._session.execute(stmt)).unique().scalar_one_or_none()

    async def list_in_scope(
        self,
        scope: TenantScope,
        *,
        limit: int,
        offset: int,
        vehicle_id: uuid.UUID | None = None,
        status: TripStatus | None = None,
    ) -> Page[Trip]:
        stmt = select(Trip).options(joinedload(Trip.vehicle))
        stmt = scope.apply(stmt, Trip.organization_id)
        if vehicle_id is not None:
            stmt = stmt.where(Trip.vehicle_id == vehicle_id)
        if status is not None:
            stmt = stmt.where(Trip.status == status.value)
        # NULLS FIRST puts pre-created NOT_STARTED trips (no started_at) at the
        # top, which is where a dispatcher expects to find the work not yet done.
        stmt = stmt.order_by(Trip.started_at.desc().nullsfirst(), Trip.created_at.desc())
        total = await self._count(stmt)
        rows = (
            (await self._session.execute(stmt.limit(limit).offset(offset)))
            .unique()
            .scalars()
            .all()
        )
        return Page(items=rows, total=total, limit=limit, offset=offset)

    async def list_active_in_scope(self, scope: TenantScope) -> Sequence[Trip]:
        """Powers the "active trips" dashboard panel and the live-map overlay."""
        stmt = (
            select(Trip)
            .where(Trip.status == TripStatus.RUNNING.value)
            .options(joinedload(Trip.vehicle), joinedload(Trip.planned_route))
            .order_by(Trip.started_at.desc())
        )
        stmt = scope.apply(stmt, Trip.organization_id)
        return (await self._session.execute(stmt)).unique().scalars().all()

    # ------------------------------------------------------------------ #
    # Writes
    # ------------------------------------------------------------------ #
    def add(self, trip: Trip) -> Trip:
        self._session.add(trip)
        return trip

    async def flush(self) -> None:
        """Flush pending changes.

        The trip service calls this explicitly and wraps it in a try/except for
        ``IntegrityError``: this is the exact instant at which
        ``uq_trips_one_active_per_vehicle`` can reject a concurrent second
        start.  Relying on autoflush would move that failure to an unpredictable
        later statement, where the service could no longer tell what violated
        what.
        """
        await self._session.flush()

    async def apply_telemetry_rollup(
        self,
        trip_id: uuid.UUID,
        *,
        distance_delta_meters: float,
        deviation_distance_meters: float | None,
    ) -> None:
        """Increment the trip's rolled-up counters.

        Written as ``SET x = x + :delta`` rather than read-modify-write so that
        concurrent telemetry processors handling the same trip cannot lose an
        update: the arithmetic happens in PostgreSQL under the row lock the
        UPDATE itself takes, so N concurrent increments produce +N.  A
        load-modify-save would produce +1 in the worst case.
        """
        values: dict[str, object] = {
            "telemetry_count": Trip.telemetry_count + 1,
            "distance_meters": Trip.distance_meters + distance_delta_meters,
        }
        if deviation_distance_meters is not None:
            # Max without a read.  COALESCE first because GREATEST(NULL, x) is
            # x in PostgreSQL but relying on that is a subtlety not worth
            # depending on, and max_deviation_meters starts NULL.
            values["max_deviation_meters"] = func.greatest(
                func.coalesce(Trip.max_deviation_meters, 0.0),
                deviation_distance_meters,
            )
        await self._session.execute(
            update(Trip).where(Trip.id == trip_id).values(**values)
        )

    async def increment_deviation_count(self, trip_id: uuid.UUID) -> None:
        await self._session.execute(
            update(Trip)
            .where(Trip.id == trip_id)
            .values(deviation_count=Trip.deviation_count + 1)
        )

    async def transition(
        self,
        trip_id: uuid.UUID,
        *,
        expected_status: TripStatus,
        new_status: TripStatus,
        started_at: datetime | None = None,
        ended_at: datetime | None = None,
        actor_user_id: uuid.UUID | None = None,
    ) -> bool:
        """Compare-and-set the trip status.  Returns whether a row changed.

        The ``status == expected_status`` predicate makes this an optimistic
        concurrency control: if another request already stopped this trip
        between our read and our write, zero rows match and we return False
        instead of overwriting their ``ended_at``.  The service turns that into
        an idempotent response rather than a corrupted trip — which is precisely
        the "repeated Stop Trip must not corrupt state" requirement.
        """
        values: dict[str, object] = {"status": new_status.value}
        if started_at is not None:
            values["started_at"] = started_at
            if actor_user_id is not None:
                values["started_by_user_id"] = actor_user_id
        if ended_at is not None:
            values["ended_at"] = ended_at
            if actor_user_id is not None:
                values["ended_by_user_id"] = actor_user_id

        result = await self._session.execute(
            update(Trip)
            .where(Trip.id == trip_id, Trip.status == expected_status.value)
            .values(**values)
        )
        return bool(result.rowcount)
