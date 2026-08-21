from __future__ import annotations

import uuid

from sqlalchemy import select

from app.domain.organizations.tenant import TenantScope
from app.models.planned_route import PlannedRoute
from app.repositories.base import Page, SqlAlchemyRepository


class RouteRepository(SqlAlchemyRepository):
    async def get_in_scope(
        self, route_id: uuid.UUID, scope: TenantScope
    ) -> PlannedRoute | None:
        stmt = select(PlannedRoute).where(PlannedRoute.id == route_id)
        stmt = scope.apply(stmt, PlannedRoute.organization_id)
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def get_for_processing(self, route_id: uuid.UUID) -> PlannedRoute | None:
        """Load a route on the telemetry path.

        Unscoped for the same reason as ``VehicleRepository.get_for_ingestion``:
        the route id came from the trip row we already resolved from the
        vehicle, so the tenant is established upstream.  The deviation service
        additionally asserts ``route.organization_id == trip.organization_id``
        before using it, so a mis-linked route cannot leak geometry across
        tenants even if a bad migration created one.
        """
        return await self._session.get(PlannedRoute, route_id)

    async def get_by_name(
        self, organization_id: uuid.UUID, name: str
    ) -> PlannedRoute | None:
        stmt = select(PlannedRoute).where(
            PlannedRoute.organization_id == organization_id,
            PlannedRoute.name == name,
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def list_in_scope(
        self, scope: TenantScope, *, limit: int, offset: int
    ) -> Page[PlannedRoute]:
        """Route list without geometry.

        ``load_only`` excludes the ``geometry`` column: a page of 50 routes at
        20 000 points each would be tens of megabytes of JSONB that the picker
        never renders.  The list endpoint returns metadata; geometry is fetched
        per-route when a map actually needs to draw it.
        """
        from sqlalchemy.orm import load_only

        stmt = (
            select(PlannedRoute)
            .options(
                load_only(
                    PlannedRoute.id,
                    PlannedRoute.organization_id,
                    PlannedRoute.name,
                    PlannedRoute.description,
                    PlannedRoute.source_filename,
                    PlannedRoute.source_format,
                    PlannedRoute.point_count,
                    PlannedRoute.total_length_meters,
                    PlannedRoute.bbox,
                    PlannedRoute.created_by_user_id,
                    PlannedRoute.created_at,
                    PlannedRoute.updated_at,
                )
            )
            .order_by(PlannedRoute.created_at.desc())
        )
        stmt = scope.apply(stmt, PlannedRoute.organization_id)
        rows, total = await self._paginate(stmt, limit, offset)
        return Page(items=rows, total=total, limit=limit, offset=offset)

    def add(self, route: PlannedRoute) -> PlannedRoute:
        self._session.add(route)
        return route

    async def flush(self) -> None:
        await self._session.flush()
