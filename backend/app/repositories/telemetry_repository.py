from __future__ import annotations

import uuid
from datetime import datetime
from typing import AsyncIterator, Sequence

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.domain.organizations.tenant import TenantScope
from app.domain.telemetry.reading import TelemetryReading
from app.models.telemetry import TelemetryReadingRow
from app.repositories.base import Page, SqlAlchemyRepository


class TelemetryRepository(SqlAlchemyRepository):
    # ------------------------------------------------------------------ #
    # Ingestion
    # ------------------------------------------------------------------ #
    async def insert_idempotent(
        self,
        reading: TelemetryReading,
        *,
        organization_id: uuid.UUID,
        trip_id: uuid.UUID,
        route_distance_meters: float | None,
    ) -> bool:
        """Insert one reading; return ``True`` if it was new.

        ``ON CONFLICT (trip_id, message_id) DO NOTHING`` is what makes telemetry
        processing idempotent under MQTT's at-least-once delivery.  The
        alternative — SELECT-then-INSERT — has the same race as any
        check-then-act: two processors handling a redelivered message both find
        nothing and both insert.

        The boolean return is load-bearing.  A duplicate must not increment
        ``telemetry_count``, must not add to ``distance_meters``, and must not
        re-evaluate the deviation state machine (which could open a second
        deviation episode).  The caller keys all of that off this value, so
        "did we actually store it" is answered by the database, not guessed.

        Note ``organization_id`` and ``trip_id`` are parameters, not fields of
        ``reading``: they are resolved server-side from the vehicle row and the
        active trip.  The device payload has no way to influence either.
        """
        stmt = (
            pg_insert(TelemetryReadingRow)
            .values(
                organization_id=organization_id,
                vehicle_id=reading.vehicle_id,
                trip_id=trip_id,
                message_id=reading.message_id,
                latitude=reading.latitude,
                longitude=reading.longitude,
                temperature_c=reading.temperature_c,
                humidity_pct=reading.humidity_pct,
                dew_point_c=reading.dew_point_c,
                elevation_m=reading.elevation_m,
                route_distance_meters=route_distance_meters,
                recorded_at=reading.recorded_at,
            )
            .on_conflict_do_nothing(constraint="uq_telemetry_trip_message")
            .returning(TelemetryReadingRow.id)
        )
        inserted_id = (await self._session.execute(stmt)).scalar_one_or_none()
        return inserted_id is not None

    # ------------------------------------------------------------------ #
    # Reads
    # ------------------------------------------------------------------ #
    async def get_last_for_trip(self, trip_id: uuid.UUID) -> TelemetryReadingRow | None:
        """Most recent reading of a trip — used to compute the distance delta.

        Uses ``ix_telemetry_trip_id_recorded_at`` backwards, so it is a single
        index seek to the end of the range regardless of trip length.
        """
        stmt = (
            select(TelemetryReadingRow)
            .where(TelemetryReadingRow.trip_id == trip_id)
            .order_by(TelemetryReadingRow.recorded_at.desc())
            .limit(1)
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def list_for_trip(
        self,
        trip_id: uuid.UUID,
        scope: TenantScope,
        *,
        limit: int,
        offset: int,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> Page[TelemetryReadingRow]:
        """Paged history for the charts and the GPS trail.

        The tenant predicate is applied here *as well as* on the trip lookup the
        route performed.  Redundant by design: a future refactor that changes
        how the route resolves the trip cannot turn this into a cross-tenant
        read.
        """
        stmt = select(TelemetryReadingRow).where(TelemetryReadingRow.trip_id == trip_id)
        stmt = scope.apply(stmt, TelemetryReadingRow.organization_id)
        if since is not None:
            stmt = stmt.where(TelemetryReadingRow.recorded_at >= since)
        if until is not None:
            stmt = stmt.where(TelemetryReadingRow.recorded_at <= until)
        stmt = stmt.order_by(TelemetryReadingRow.recorded_at.asc())
        rows, total = await self._paginate(stmt, limit, offset)
        return Page(items=rows, total=total, limit=limit, offset=offset)

    async def stream_for_trip(
        self,
        trip_id: uuid.UUID,
        scope: TenantScope,
        *,
        batch_size: int = 1000,
    ) -> AsyncIterator[Sequence[TelemetryReadingRow]]:
        """Yield a trip's readings in batches, for the CSV export.

        Keyset pagination on ``(recorded_at, id)`` rather than LIMIT/OFFSET.
        OFFSET makes the database walk and discard every prior row, so exporting
        a 500 000-row trip in 500-row pages costs O(n²) work.  Seeking on the
        last key seen is O(n) total and uses the same index the whole way.

        ``id`` is the tiebreaker: several readings can share a ``recorded_at``
        (devices report at coarse timestamp resolution), and a keyset on a
        non-unique column alone either skips or repeats rows at batch
        boundaries.

        Batches, not rows: one round trip per 1000 rows keeps the export
        streaming without holding the whole trip in memory.
        """
        last_recorded_at: datetime | None = None
        last_id: int | None = None

        while True:
            stmt = select(TelemetryReadingRow).where(
                TelemetryReadingRow.trip_id == trip_id
            )
            stmt = scope.apply(stmt, TelemetryReadingRow.organization_id)
            if last_recorded_at is not None and last_id is not None:
                stmt = stmt.where(
                    (TelemetryReadingRow.recorded_at > last_recorded_at)
                    | (
                        (TelemetryReadingRow.recorded_at == last_recorded_at)
                        & (TelemetryReadingRow.id > last_id)
                    )
                )
            stmt = stmt.order_by(
                TelemetryReadingRow.recorded_at.asc(), TelemetryReadingRow.id.asc()
            ).limit(batch_size)

            rows = (await self._session.execute(stmt)).scalars().all()
            if not rows:
                return
            yield rows
            last_recorded_at = rows[-1].recorded_at
            last_id = rows[-1].id
            if len(rows) < batch_size:
                return

    async def latest_per_vehicle(
        self, scope: TenantScope, vehicle_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, TelemetryReadingRow]:
        """Latest reading for each of a set of vehicles.

        Used to hydrate the live map with full sensor values on first load (the
        ``vehicles`` presence cache holds position only).  Implemented as
        ``DISTINCT ON``, PostgreSQL's efficient "first row per group": with
        ``ix_telemetry_vehicle_id_recorded_at`` it is one ordered scan that stops
        at the first row of each group, instead of a window function over the
        whole partition.
        """
        if not vehicle_ids:
            return {}
        stmt = (
            select(TelemetryReadingRow)
            .where(TelemetryReadingRow.vehicle_id.in_(vehicle_ids))
            .order_by(
                TelemetryReadingRow.vehicle_id,
                TelemetryReadingRow.recorded_at.desc(),
            )
            .distinct(TelemetryReadingRow.vehicle_id)
        )
        stmt = scope.apply(stmt, TelemetryReadingRow.organization_id)
        rows = (await self._session.execute(stmt)).scalars().all()
        return {row.vehicle_id: row for row in rows}
