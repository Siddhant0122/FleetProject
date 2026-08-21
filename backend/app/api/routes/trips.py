"""Trip lifecycle endpoints.

Two patterns recur here and are worth stating once:

**Idempotency.**  Start and stop accept an optional ``Idempotency-Key``.  The
underlying operations are already safe against duplication (a unique index for
start, a compare-and-set for stop); the key exists so a client whose response
was lost receives the *original* result instead of a 409 it has to interpret.

**Post-commit effects.**  Live WebSocket events are published from a background
task, never inline.  Publishing before the commit could announce a trip start
that then rolled back, and every connected dashboard would show a trip the
database does not have.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, Path, Query, status
from fastapi.responses import JSONResponse

from app.api.dependencies import (
    IdempotencyKeyDep,
    IdempotencyStoreDep,
    LiveBusDep,
    PaginationDep,
    PrincipalDep,
    ScopeDep,
    ScopedOrgDep,
    TripRepoDep,
    TripServiceDep,
)
from app.api.idempotent import IdempotentWrite
from app.api.mappers import to_trip
from app.api.middleware.rate_limit import RateLimitBuckets, user_rate_limit
from app.core.exceptions import TenantAccessError
from app.core.logging import get_logger
from app.domain.trips.state_machine import TripStatus
from app.models.trip import Trip
from app.schemas.common import ErrorResponse, PaginatedResponse
from app.schemas.trip import (
    TripCreateRequest,
    TripResponse,
    TripRouteAssignRequest,
    TripStartRequest,
    TripStopRequest,
)
from app.services.live_bus import LiveEventBus

logger = get_logger(__name__)

router = APIRouter(tags=["trips"])

VehicleIdPath = Annotated[uuid.UUID, Path(description="Vehicle id.")]
TripIdPath = Annotated[uuid.UUID, Path(description="Trip id.")]


def _trip_event(trip: Trip) -> dict:
    return {
        "type": "trip",
        "organization_id": str(trip.organization_id),
        "trip_id": str(trip.id),
        "vehicle_id": str(trip.vehicle_id),
        "status": trip.status,
        "occurred_at": (trip.ended_at or trip.started_at or trip.created_at).isoformat(),
    }


async def _announce(bus: LiveEventBus, trip_event: dict, organization_id: uuid.UUID) -> None:
    """Publish a trip event.  Runs post-response; failures are logged only.

    A dropped live event costs a dashboard one stale row until its next refetch.
    It must never turn a successful trip start into an error for the operator
    who pressed the button.
    """
    await bus.publish(organization_id, trip_event)


# --------------------------------------------------------------------------- #
# Start / stop
# --------------------------------------------------------------------------- #
@router.post(
    "/vehicles/{vehicle_id}/trips/start",
    response_model=TripResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Start a trip for a vehicle",
    responses={
        404: {"model": ErrorResponse, "description": "Vehicle not in your organization."},
        409: {
            "model": ErrorResponse,
            "description": "The vehicle already has a running trip.",
        },
    },
    dependencies=[Depends(user_rate_limit(RateLimitBuckets.WRITE))],
)
async def start_trip(
    vehicle_id: VehicleIdPath,
    payload: TripStartRequest,
    background: BackgroundTasks,
    principal: PrincipalDep,
    scope: ScopeDep,
    service: TripServiceDep,
    bus: LiveBusDep,
    idempotency_key: IdempotencyKeyDep,
    store: IdempotencyStoreDep,
) -> TripResponse | JSONResponse:
    """Create and start a trip atomically.

    See ``TripService.start_trip`` for the transaction boundary and the
    application-check-vs-database-guarantee reasoning.  A concurrent second
    start returns 409 ``duplicate_active_trip`` — never a second trip.
    """
    guard = IdempotentWrite(
        store,
        scope="trip:start",
        key=idempotency_key,
        user_id=str(principal.user_id),
        payload={"vehicle_id": str(vehicle_id), **payload.model_dump(mode="json")},
    )
    replay = await guard.check()
    if replay is not None:
        return replay

    try:
        trip = await service.start_trip(
            principal=principal,
            scope=scope,
            vehicle_id=vehicle_id,
            planned_route_id=payload.planned_route_id,
            notes=payload.notes,
        )
    except Exception:
        await guard.release()
        raise

    response = to_trip(trip, include_relations=False)
    guard.schedule_store(background, status_code=201, model=response)
    background.add_task(_announce, bus, _trip_event(trip), trip.organization_id)
    return response


@router.post(
    "/vehicles/{vehicle_id}/trips/stop",
    response_model=TripResponse,
    summary="Stop a vehicle's running trip",
    responses={
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse, "description": "No running trip to stop."},
    },
    dependencies=[Depends(user_rate_limit(RateLimitBuckets.WRITE))],
)
async def stop_trip(
    vehicle_id: VehicleIdPath,
    payload: TripStopRequest,
    background: BackgroundTasks,
    principal: PrincipalDep,
    scope: ScopeDep,
    service: TripServiceDep,
    bus: LiveBusDep,
    idempotency_key: IdempotencyKeyDep,
    store: IdempotencyStoreDep,
) -> TripResponse | JSONResponse:
    """Stop the vehicle's running trip.

    After this commits, the trip gate is closed: ``TelemetryService`` rejects any
    further readings for this trip because ``COMPLETED.accepts_telemetry`` is
    False.  Readings already in flight from the device are dropped rather than
    appended, which is the "nothing recorded after trip stop" requirement.

    Repeated calls cannot corrupt state — the transition is a compare-and-set on
    the status column, so a duplicate updates zero rows and returns the trip as
    it already is.
    """
    guard = IdempotentWrite(
        store,
        scope="trip:stop",
        key=idempotency_key,
        user_id=str(principal.user_id),
        payload={"vehicle_id": str(vehicle_id), **payload.model_dump(mode="json")},
    )
    replay = await guard.check()
    if replay is not None:
        return replay

    try:
        trip = await service.stop_trip(
            principal=principal,
            scope=scope,
            vehicle_id=vehicle_id,
            notes=payload.notes,
        )
    except Exception:
        await guard.release()
        raise

    response = to_trip(trip, include_relations=False)
    guard.schedule_store(background, status_code=200, model=response)
    background.add_task(_announce, bus, _trip_event(trip), trip.organization_id)
    return response


# --------------------------------------------------------------------------- #
# Pre-created (NOT_STARTED) trips
# --------------------------------------------------------------------------- #
@router.post(
    "/vehicles/{vehicle_id}/trips",
    response_model=TripResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Pre-create a trip in NOT_STARTED (dispatch planning)",
    dependencies=[Depends(user_rate_limit(RateLimitBuckets.WRITE))],
)
async def create_pending_trip(
    vehicle_id: VehicleIdPath,
    payload: TripCreateRequest,
    principal: PrincipalDep,
    scope: ScopeDep,
    service: TripServiceDep,
) -> TripResponse:
    """Assign work ahead of time.

    This is what makes NOT_STARTED a real state rather than a decorative enum
    member: dispatch creates the trip with its planned route now, and the driver
    starts it later.  Multiple pending trips may coexist with a running one —
    the unique index constrains only RUNNING rows.
    """
    trip = await service.create_pending_trip(
        principal=principal,
        scope=scope,
        vehicle_id=vehicle_id,
        planned_route_id=payload.planned_route_id,
        notes=payload.notes,
    )
    return to_trip(trip, include_relations=False)


@router.post(
    "/trips/{trip_id}/start",
    response_model=TripResponse,
    summary="Start a pre-created trip (NOT_STARTED -> RUNNING)",
    responses={
        409: {
            "model": ErrorResponse,
            "description": "Invalid state transition, or the vehicle is already running a trip.",
        }
    },
    dependencies=[Depends(user_rate_limit(RateLimitBuckets.WRITE))],
)
async def start_pending_trip(
    trip_id: TripIdPath,
    background: BackgroundTasks,
    principal: PrincipalDep,
    scope: ScopeDep,
    service: TripServiceDep,
    bus: LiveBusDep,
) -> TripResponse:
    trip = await service.start_pending_trip(
        principal=principal, scope=scope, trip_id=trip_id
    )
    background.add_task(_announce, bus, _trip_event(trip), trip.organization_id)
    return to_trip(trip, include_relations=False)


@router.post(
    "/trips/{trip_id}/stop",
    response_model=TripResponse,
    summary="Stop a specific trip (idempotent)",
    dependencies=[Depends(user_rate_limit(RateLimitBuckets.WRITE))],
)
async def stop_trip_by_id(
    trip_id: TripIdPath,
    payload: TripStopRequest,
    background: BackgroundTasks,
    principal: PrincipalDep,
    scope: ScopeDep,
    service: TripServiceDep,
    bus: LiveBusDep,
) -> TripResponse:
    """Stop a trip by id.

    Naturally idempotent with no Redis involvement: a second call finds the trip
    already COMPLETED and returns it with ``idempotent_replay=true``.  The
    vehicle-scoped stop endpoint cannot do this — "the running trip" stops
    existing once it is stopped — which is why both exist.
    """
    trip, already_stopped = await service.stop_trip_by_id(
        principal=principal, scope=scope, trip_id=trip_id, notes=payload.notes
    )
    if not already_stopped:
        background.add_task(_announce, bus, _trip_event(trip), trip.organization_id)
    return to_trip(
        trip, include_relations=False, idempotent_replay=already_stopped
    )


# --------------------------------------------------------------------------- #
# Reads
# --------------------------------------------------------------------------- #
@router.get(
    "/trips",
    response_model=PaginatedResponse[TripResponse],
    summary="List trips in scope",
)
async def list_trips(
    scope: ScopedOrgDep,
    repository: TripRepoDep,
    pagination: PaginationDep,
    trip_status: Annotated[
        TripStatus | None, Query(alias="status", description="Filter by trip state.")
    ] = None,
    vehicle_id: Annotated[uuid.UUID | None, Query()] = None,
) -> PaginatedResponse[TripResponse]:
    """Read directly through the repository.

    There is no business rule here beyond tenant scoping, which the repository
    already enforces via ``TenantScope``.  Wrapping this in a service method
    that only forwards the call would be indirection with no invariant to
    protect — worth stating, because the *writes* deliberately do go through a
    service.
    """
    page = await repository.list_in_scope(
        scope,
        limit=pagination.limit,
        offset=pagination.offset,
        vehicle_id=vehicle_id,
        status=trip_status,
    )
    return PaginatedResponse.build(
        [to_trip(trip) for trip in page.items],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get(
    "/vehicles/{vehicle_id}/trips",
    response_model=PaginatedResponse[TripResponse],
    summary="Trip history for one vehicle",
)
async def list_vehicle_trips(
    vehicle_id: VehicleIdPath,
    scope: ScopeDep,
    repository: TripRepoDep,
    pagination: PaginationDep,
    trip_status: Annotated[TripStatus | None, Query(alias="status")] = None,
) -> PaginatedResponse[TripResponse]:
    page = await repository.list_in_scope(
        scope,
        limit=pagination.limit,
        offset=pagination.offset,
        vehicle_id=vehicle_id,
        status=trip_status,
    )
    return PaginatedResponse.build(
        [to_trip(trip) for trip in page.items],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get(
    "/trips/{trip_id}",
    response_model=TripResponse,
    summary="Read one trip",
    responses={404: {"model": ErrorResponse}},
)
async def get_trip(
    trip_id: TripIdPath,
    scope: ScopeDep,
    repository: TripRepoDep,
) -> TripResponse:
    trip = await repository.get_in_scope_with_relations(trip_id, scope)
    if trip is None:
        # 404, not 403: confirming that a trip id exists would let one tenant
        # enumerate another's primary keys.
        raise TenantAccessError("Trip not found.")
    return to_trip(trip)


@router.post(
    "/trips/{trip_id}/route",
    response_model=TripResponse,
    summary="Assign or change a trip's planned route",
    responses={
        404: {"model": ErrorResponse},
        409: {"model": ErrorResponse, "description": "Trip already finished."},
    },
    dependencies=[Depends(user_rate_limit(RateLimitBuckets.WRITE))],
)
async def assign_trip_route(
    trip_id: TripIdPath,
    payload: TripRouteAssignRequest,
    principal: PrincipalDep,
    scope: ScopeDep,
    service: TripServiceDep,
) -> TripResponse:
    """Attach a planned route, enabling deviation detection for this trip.

    Allowed while NOT_STARTED or RUNNING — re-routing mid-journey is a real
    operation.  Refused once the trip is finished, because rewriting the plan
    would invalidate the deviation history already recorded against the old one.
    """
    trip = await service.assign_route(
        principal=principal,
        scope=scope,
        trip_id=trip_id,
        planned_route_id=payload.planned_route_id,
    )
    return to_trip(trip, include_relations=False)
