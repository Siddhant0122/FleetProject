from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import func, select, update

from app.domain.organizations.tenant import TenantScope
from app.models.route_deviation import RouteDeviation
from app.repositories.base import Page, SqlAlchemyRepository


class DeviationRepository(SqlAlchemyRepository):
    async def get_open_for_trip(self, trip_id: uuid.UUID) -> RouteDeviation | None:
        """The currently-unresolved deviation episode for a trip, if any.

        This is what makes the deviation state machine's ``previous_state``
        durable: the state lives in PostgreSQL (episode open / no episode open),
        not in a worker's memory. A restarted or rescheduled processor therefore
        resumes with the correct state instead of re-alerting on a deviation it
        already reported.  Backed by ``uq_route_deviations_one_open_per_trip``.
        """
        stmt = select(RouteDeviation).where(
            RouteDeviation.trip_id == trip_id,
            RouteDeviation.resolved_at.is_(None),
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def list_in_scope(
        self,
        scope: TenantScope,
        *,
        limit: int,
        offset: int,
        trip_id: uuid.UUID | None = None,
        open_only: bool = False,
    ) -> Page[RouteDeviation]:
        stmt = select(RouteDeviation)
        stmt = scope.apply(stmt, RouteDeviation.organization_id)
        if trip_id is not None:
            stmt = stmt.where(RouteDeviation.trip_id == trip_id)
        if open_only:
            stmt = stmt.where(RouteDeviation.resolved_at.is_(None))
        stmt = stmt.order_by(RouteDeviation.detected_at.desc())
        rows, total = await self._paginate(stmt, limit, offset)
        return Page(items=rows, total=total, limit=limit, offset=offset)

    def add(self, deviation: RouteDeviation) -> RouteDeviation:
        self._session.add(deviation)
        return deviation

    async def flush(self) -> None:
        """Flush.  May raise ``IntegrityError`` on
        ``uq_route_deviations_one_open_per_trip`` if a concurrent processor
        opened an episode for the same trip first — which the service treats as
        "already open", not as an error.
        """
        await self._session.flush()

    async def widen(self, deviation_id: uuid.UUID, distance_meters: float) -> None:
        """Raise ``max_distance_meters`` if this reading is worse.

        ``GREATEST`` in SQL rather than a Python comparison: two processors can
        widen the same episode concurrently, and a read-modify-write would let
        the smaller value win.
        """
        await self._session.execute(
            update(RouteDeviation)
            .where(RouteDeviation.id == deviation_id)
            .values(
                max_distance_meters=func.greatest(
                    RouteDeviation.max_distance_meters, distance_meters
                )
            )
        )

    async def resolve(
        self, deviation_id: uuid.UUID, resolved_at: datetime
    ) -> bool:
        """Close an episode.  Returns whether this call was the one that closed it.

        The ``resolved_at IS NULL`` predicate makes it a compare-and-set, so a
        redelivered "back on route" reading cannot move an already-recorded
        resolution timestamp forward.
        """
        result = await self._session.execute(
            update(RouteDeviation)
            .where(
                RouteDeviation.id == deviation_id,
                RouteDeviation.resolved_at.is_(None),
            )
            .values(resolved_at=resolved_at)
        )
        return bool(result.rowcount)

    async def resolve_all_for_trip(
        self, trip_id: uuid.UUID, resolved_at: datetime
    ) -> int:
        """Close any open episode when a trip stops.

        Without this, stopping a trip while off-route would leave an episode
        open forever, and the partial unique index would then block a future
        deviation record for that trip. Trip stop is the natural point to
        finalise it.
        """
        result = await self._session.execute(
            update(RouteDeviation)
            .where(
                RouteDeviation.trip_id == trip_id,
                RouteDeviation.resolved_at.is_(None),
            )
            .values(resolved_at=resolved_at)
        )
        return int(result.rowcount or 0)
