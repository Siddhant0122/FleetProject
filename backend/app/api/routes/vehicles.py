"""Vehicle CRUD and the live-map snapshot."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, status

from app.api.dependencies import (
    PaginationDep,
    PrincipalDep,
    ScopeDep,
    ScopedOrgDep,
    SettingsDep,
    VehicleServiceDep,
)
from app.api.mappers import to_vehicle
from app.api.middleware.rate_limit import RateLimitBuckets, user_rate_limit
from app.core.exceptions import AuthorizationError
from app.schemas.common import ErrorResponse, PaginatedResponse
from app.schemas.vehicle import (
    FleetSnapshotResponse,
    VehicleCreateRequest,
    VehicleResponse,
    VehicleUpdateRequest,
)

router = APIRouter(tags=["vehicles"])

VehicleIdPath = Annotated[uuid.UUID, Path(description="Vehicle id.")]


@router.get(
    "/fleet/snapshot",
    response_model=FleetSnapshotResponse,
    summary="Full fleet state for the live map (snapshot-then-stream)",
)
async def fleet_snapshot(
    scope: ScopedOrgDep,
    service: VehicleServiceDep,
    settings: SettingsDep,
) -> FleetSnapshotResponse:
    """The map's initial state; deltas then arrive over ``/ws/live``.

    Registered under ``/fleet/`` rather than ``/vehicles/snapshot`` to avoid
    competing with ``/vehicles/{vehicle_id}`` — a literal segment that shares a
    prefix with a path parameter is resolved by declaration order, which is a
    fragile thing to depend on.  A separate prefix removes the ambiguity.

    Unpaginated: a map has to plot the whole fleet, so paginating it would just
    mean N requests. The bound is the tenant. At six-figure fleets this becomes
    a viewport query; only the signature changes.
    """
    views = await service.fleet_snapshot(scope=scope)
    return FleetSnapshotResponse(
        vehicles=[to_vehicle(view) for view in views],
        generated_at=datetime.now(timezone.utc),
        # Sent so the client's presence badges use the server's threshold rather
        # than a hardcoded copy that could drift from the backend's config.
        offline_threshold_seconds=settings.VEHICLE_OFFLINE_THRESHOLD_SECONDS,
    )


@router.get(
    "/vehicles",
    response_model=PaginatedResponse[VehicleResponse],
    summary="List vehicles in scope",
)
async def list_vehicles(
    scope: ScopedOrgDep,
    service: VehicleServiceDep,
    pagination: PaginationDep,
    search: Annotated[str | None, Query(max_length=128)] = None,
    include_inactive: Annotated[bool, Query()] = False,
) -> PaginatedResponse[VehicleResponse]:
    page, views = await service.list_views(
        scope=scope,
        limit=pagination.limit,
        offset=pagination.offset,
        search=search,
        include_inactive=include_inactive,
    )
    return PaginatedResponse.build(
        [to_vehicle(view) for view in views],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
    )


@router.post(
    "/vehicles",
    response_model=VehicleResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Add a vehicle to a fleet",
    responses={
        409: {"model": ErrorResponse, "description": "device_code already used."},
        403: {"model": ErrorResponse},
    },
    dependencies=[Depends(user_rate_limit(RateLimitBuckets.WRITE))],
)
async def create_vehicle(
    payload: VehicleCreateRequest,
    principal: PrincipalDep,
    scope: ScopeDep,
    service: VehicleServiceDep,
) -> VehicleResponse:
    """Create a vehicle.

    Target-organization resolution is the security-relevant part:

    * an org-scoped caller always writes into its own tenant, and a
      body-supplied ``organization_id`` is **ignored** unless it matches — a
      mismatch is a 404 via ``require_allows``, not a silent redirect;
    * a super admin has no implicit tenant and must name one, because defaulting
      would mean guessing where a vehicle belongs.
    """
    if principal.is_super_admin:
        if payload.organization_id is None:
            raise AuthorizationError(
                "Super admins must specify organization_id when creating a vehicle."
            )
        target_organization_id = payload.organization_id
    else:
        target_organization_id = scope.require_single_organization()
        if (
            payload.organization_id is not None
            and payload.organization_id != target_organization_id
        ):
            # Explicit cross-tenant write attempt.  Rejected as not-found so the
            # response does not confirm that the other organization exists.
            scope.require_allows(payload.organization_id)

    vehicle = await service.create(
        principal=principal,
        scope=scope,
        organization_id=target_organization_id,
        device_code=payload.device_code,
        name=payload.name,
        make=payload.make,
        model=payload.model,
        license_plate=payload.license_plate,
    )
    view = await service.get_view(
        scope=scope.narrow_to(target_organization_id), vehicle_id=vehicle.id
    )
    return to_vehicle(view)


@router.get(
    "/vehicles/{vehicle_id}",
    response_model=VehicleResponse,
    summary="Read one vehicle",
    responses={404: {"model": ErrorResponse}},
)
async def get_vehicle(
    vehicle_id: VehicleIdPath,
    scope: ScopeDep,
    service: VehicleServiceDep,
) -> VehicleResponse:
    view = await service.get_view(scope=scope, vehicle_id=vehicle_id)
    return to_vehicle(view)


@router.patch(
    "/vehicles/{vehicle_id}",
    response_model=VehicleResponse,
    summary="Update a vehicle",
    responses={404: {"model": ErrorResponse}},
    dependencies=[Depends(user_rate_limit(RateLimitBuckets.WRITE))],
)
async def update_vehicle(
    vehicle_id: VehicleIdPath,
    payload: VehicleUpdateRequest,
    principal: PrincipalDep,
    scope: ScopeDep,
    service: VehicleServiceDep,
) -> VehicleResponse:
    await service.update(
        principal=principal,
        scope=scope,
        vehicle_id=vehicle_id,
        name=payload.name,
        make=payload.make,
        model=payload.model,
        license_plate=payload.license_plate,
        is_active=payload.is_active,
    )
    view = await service.get_view(scope=scope, vehicle_id=vehicle_id)
    return to_vehicle(view)
