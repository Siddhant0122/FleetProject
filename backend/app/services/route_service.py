"""Planned-route management.

Transaction boundary: one INSERT.  Parsing happens *before* the transaction
opens — CPU work has no business holding a database transaction open, and a
malformed file must be rejected without ever having started one.
"""

from __future__ import annotations

import uuid

from sqlalchemy.exc import IntegrityError

from app.core.config import Settings
from app.core.exceptions import (
    InvalidRouteError,
    ResourceConflictError,
    TenantAccessError,
)
from app.core.logging import get_logger
from app.domain.organizations.tenant import TenantScope
from app.domain.users.principal import Principal
from app.domain.users.roles import Permission
from app.models.planned_route import PlannedRoute
from app.repositories.route_repository import RouteRepository
from app.services.route_parser import ParsedRoute, parse_kml

logger = get_logger(__name__)

#: Extensions we accept.  The extension is a *hint* only — content is what is
#: actually validated by the parser, because a filename is trivially forged.
ALLOWED_EXTENSIONS = {".kml"}


class RouteService:
    def __init__(self, routes: RouteRepository, settings: Settings) -> None:
        self._routes = routes
        self._settings = settings

    def validate_upload(self, *, filename: str | None, content: bytes) -> None:
        """Pre-parse checks: size and extension.

        Size is checked against the already-read bytes.  The route layer reads
        the body with a cap so an oversized upload is rejected during streaming
        rather than after being buffered in full — checking the length of
        something you have already loaded into memory does not protect the
        memory.
        """
        if len(content) == 0:
            raise InvalidRouteError("The uploaded file is empty.")
        if len(content) > self._settings.ROUTE_UPLOAD_MAX_BYTES:
            raise InvalidRouteError(
                f"File exceeds the maximum size of "
                f"{self._settings.ROUTE_UPLOAD_MAX_BYTES // 1024} KiB."
            )
        if filename:
            lowered = filename.lower()
            if not any(lowered.endswith(ext) for ext in ALLOWED_EXTENSIONS):
                raise InvalidRouteError(
                    f"Unsupported file type. Allowed: "
                    f"{', '.join(sorted(ALLOWED_EXTENSIONS))}."
                )

    def parse(self, content: bytes) -> ParsedRoute:
        return parse_kml(content, max_points=self._settings.ROUTE_MAX_POINTS)

    async def create_from_upload(
        self,
        *,
        principal: Principal,
        scope: TenantScope,
        organization_id: uuid.UUID,
        name: str,
        description: str | None,
        filename: str | None,
        parsed: ParsedRoute,
    ) -> PlannedRoute:
        """Persist a parsed route.

        ``organization_id`` is resolved by the route layer from the caller's
        scope (or, for a super admin, from an explicit parameter validated
        against that scope) — never taken from the multipart body directly.
        ``scope.require_allows`` re-asserts it here so this service is safe to
        call from anywhere.
        """
        principal.require(Permission.MANAGE_ROUTES)
        scope.require_allows(organization_id)

        geometry = parsed.geometry
        route = PlannedRoute(
            organization_id=organization_id,
            name=name.strip(),
            description=(description.strip() if description else None),
            # Store only the basename and cap the length: a client-supplied
            # filename can contain path separators and is displayed in the UI.
            # It is metadata, never used to open anything on disk.
            source_filename=(filename.split("/")[-1].split("\\")[-1][:512] if filename else None),
            source_format="kml",
            geometry=geometry.to_stored(),
            point_count=len(geometry.points),
            total_length_meters=geometry.total_length_meters,
            bbox=geometry.bounding_box.to_dict(),
            created_by_user_id=principal.user_id,
        )
        self._routes.add(route)
        try:
            await self._routes.flush()
        except IntegrityError as exc:
            if "uq_planned_routes_org_name" in str(getattr(exc, "orig", exc)):
                raise ResourceConflictError(
                    f"A route named '{name}' already exists in this organization."
                ) from exc
            raise

        logger.info(
            "route uploaded",
            extra={
                "planned_route_id": str(route.id),
                "organization_id": str(organization_id),
                "point_count": route.point_count,
                "length_meters": round(route.total_length_meters, 1),
                "warning_count": len(parsed.warnings),
            },
        )
        return route

    async def get_detail(
        self, *, route_id: uuid.UUID, scope: TenantScope, max_points: int
    ) -> tuple[PlannedRoute, list[tuple[float, float]], bool]:
        """Route plus (possibly simplified) coordinates for rendering.

        Returns ``(route, [(lat, lon), ...], truncated)``.  Simplification is
        applied server-side because sending 20 000 points to a map that renders
        at ~1 000 px wide wastes bandwidth on both ends for pixels that overlap.
        The flag is returned so the UI can say so rather than silently showing a
        lossy line.
        """
        route = await self._routes.get_in_scope(route_id, scope)
        if route is None:
            raise TenantAccessError("Route not found.")

        geometry = route.to_geometry()
        truncated = len(geometry.points) > max_points
        if truncated:
            geometry = geometry.simplified(max_points)

        return route, [(lat, lon) for lon, lat in geometry.points], truncated

    async def delete(
        self, *, principal: Principal, scope: TenantScope, route_id: uuid.UUID
    ) -> None:
        """Delete a route.

        Trips that reference it keep their history: the FK is ``ON DELETE SET
        NULL``, so a finished trip's recorded deviations survive while its plan
        pointer becomes null.  Deleting the journey history along with the plan
        would be a destructive surprise, and cascading it is exactly the sort of
        default that quietly loses customer data.
        """
        principal.require(Permission.MANAGE_ROUTES)
        route = await self._routes.get_in_scope(route_id, scope)
        if route is None:
            raise TenantAccessError("Route not found.")
        await self._routes.session.delete(route)
        logger.info("route deleted", extra={"planned_route_id": str(route_id)})
