from __future__ import annotations

import uuid
from datetime import datetime
from typing import Sequence

from sqlalchemy import select, update
from sqlalchemy.orm import joinedload

from app.domain.organizations.tenant import TenantScope
from app.models.vehicle import Vehicle
from app.repositories.base import Page, SqlAlchemyRepository


class VehicleRepository(SqlAlchemyRepository):
    """Notice what is *absent*: there is no ``get(vehicle_id)``.

    The brief calls this out explicitly, and the enforcement here is structural
    — the only single-vehicle read is ``get_in_scope``, which cannot be called
    without a ``TenantScope``.  The two exceptions are named so they cannot be
    used by accident: ``get_for_ingestion`` (the MQTT path, which *derives* the
    tenant rather than checking it) and ``lock_for_update`` (which must lock by
    primary key before it can filter, and therefore re-asserts ownership).
    """

    # ------------------------------------------------------------------ #
    # Reads
    # ------------------------------------------------------------------ #
    async def get_in_scope(
        self, vehicle_id: uuid.UUID, scope: TenantScope
    ) -> Vehicle | None:
        stmt = select(Vehicle).where(Vehicle.id == vehicle_id)
        stmt = scope.apply(stmt, Vehicle.organization_id)
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def get_for_ingestion(self, vehicle_id: uuid.UUID) -> Vehicle | None:
        """Resolve a vehicle from an MQTT topic segment.

        Intentionally unscoped: at this point there is no authenticated tenant.
        The organization is *derived* from the row returned here and everything
        downstream (telemetry insert, Redis channel, alerts) uses that derived
        value — so a hostile publisher naming another tenant's vehicle id can
        only write telemetry that the vehicle's real owner sees, never data into
        a fleet of the publisher's choosing.

        ``organization`` is eager-loaded because the alert path needs the tenant
        name for the email subject.  Lazy loading it would raise
        ``MissingGreenlet`` under the async session — an implicit IO that the
        async ORM deliberately refuses — so the join is explicit here rather
        than a latent crash on the one code path that only runs when a vehicle
        goes off route.
        """
        stmt = (
            select(Vehicle)
            .where(Vehicle.id == vehicle_id)
            .options(joinedload(Vehicle.organization))
        )
        return (await self._session.execute(stmt)).unique().scalar_one_or_none()

    async def get_by_device_code(
        self, organization_id: uuid.UUID, device_code: str
    ) -> Vehicle | None:
        stmt = select(Vehicle).where(
            Vehicle.organization_id == organization_id,
            Vehicle.device_code == device_code,
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def list_in_scope(
        self,
        scope: TenantScope,
        *,
        limit: int,
        offset: int,
        include_inactive: bool = False,
        search: str | None = None,
    ) -> Page[Vehicle]:
        stmt = select(Vehicle)
        stmt = scope.apply(stmt, Vehicle.organization_id)
        if not include_inactive:
            stmt = stmt.where(Vehicle.is_active.is_(True))
        if search:
            pattern = f"%{search.strip()}%"
            # ilike on name/device_code: unindexed, but bounded by the tenant
            # predicate that precedes it, so the scan is over one fleet (tens to
            # thousands of rows), not the whole table.  A trigram index is the
            # answer if fleets ever reach six figures.
            stmt = stmt.where(
                Vehicle.name.ilike(pattern) | Vehicle.device_code.ilike(pattern)
            )
        stmt = stmt.order_by(Vehicle.name.asc())
        rows, total = await self._paginate(stmt, limit, offset)
        return Page(items=rows, total=total, limit=limit, offset=offset)

    async def list_all_in_scope(self, scope: TenantScope) -> Sequence[Vehicle]:
        """Unpaginated fleet read for the live map's initial snapshot.

        Safe because a fleet is bounded by a tenant, and the map has to plot
        every vehicle anyway — paginating it would just mean N requests.  At
        100 000 vehicles per tenant this becomes a viewport-bounded query
        (``WHERE last_latitude BETWEEN ...``); the signature is the only thing
        that would change.
        """
        stmt = select(Vehicle).where(Vehicle.is_active.is_(True))
        stmt = scope.apply(stmt, Vehicle.organization_id)
        return (await self._session.execute(stmt.order_by(Vehicle.name.asc()))).scalars().all()

    # ------------------------------------------------------------------ #
    # Locking
    # ------------------------------------------------------------------ #
    async def lock_for_update(self, vehicle_id: uuid.UUID) -> Vehicle | None:
        """``SELECT ... FOR UPDATE`` on one vehicle row.

        Why lock the *vehicle* to protect the *trips* table: the invariant is
        "at most one running trip per vehicle", and you cannot lock trip rows
        that do not exist yet.  The vehicle row is the natural mutex for
        everything scoped to that vehicle, and it always exists.

        Effect: concurrent start-trip requests for one vehicle serialise here,
        so the loser observes the winner's committed trip and gets a clean
        "already running" 409 instead of racing to the unique index.  The index
        is still the guarantee (this lock is an optimisation for error quality,
        not the correctness mechanism) — see ``models/trip.py``.

        The caller *must* re-check ownership afterwards: this query is by primary
        key, because a tenant predicate in a locking read would leave the row
        unlocked when the predicate does not match.
        """
        stmt = select(Vehicle).where(Vehicle.id == vehicle_id).with_for_update()
        return (await self._session.execute(stmt)).scalar_one_or_none()

    # ------------------------------------------------------------------ #
    # Writes
    # ------------------------------------------------------------------ #
    def add(self, vehicle: Vehicle) -> Vehicle:
        self._session.add(vehicle)
        return vehicle

    async def touch_presence(
        self,
        vehicle_id: uuid.UUID,
        *,
        seen_at: datetime,
        latitude: float,
        longitude: float,
    ) -> None:
        """Update the presence cache from a telemetry reading.

        Issued as a single ``UPDATE`` rather than load-mutate-flush so the
        telemetry path does not need the ORM identity map, and so the write
        touches one row with no read.

        ``last_seen_at < :seen_at`` guard: telemetry can arrive out of order
        (two MQTT processors, or a device flushing a buffer after reconnect).
        Without the guard an older reading could overwrite a newer position and
        make a vehicle appear to jump backwards on the live map.  With it, a
        late message updates nothing — which is correct, because presence means
        "the newest thing we know".
        """
        stmt = (
            update(Vehicle)
            .where(
                Vehicle.id == vehicle_id,
                (Vehicle.last_seen_at.is_(None)) | (Vehicle.last_seen_at < seen_at),
            )
            .values(
                last_seen_at=seen_at,
                last_latitude=latitude,
                last_longitude=longitude,
            )
        )
        await self._session.execute(stmt)

    async def flush(self) -> None:
        await self._session.flush()
