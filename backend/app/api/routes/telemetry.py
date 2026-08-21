"""Historical telemetry reads.

Two shapes for the same data, because two consumers want different things:

* ``/trips/{id}/telemetry`` — paginated full readings, for the sensor charts and
  for anything that needs every field.
* ``/trips/{id}/track``     — the GPS trail only, server-downsampled.  A
  20 000-point trail as full reading DTOs is ~4 MB of JSON; as track points it
  is ~600 KB, and a map cannot render more points than it has pixels anyway.

Offering only the first would make the map endpoint slow for no benefit;
offering only the second would make the charts impossible.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Path, Query

from app.api.dependencies import (
    DeviationRepoDep,
    PaginationDep,
    ScopeDep,
    TelemetryRepoDep,
    TripRepoDep,
)
from app.api.mappers import to_deviation, to_telemetry_reading, to_track_point
from app.core.exceptions import TenantAccessError
from app.schemas.common import ErrorResponse, PaginatedResponse
from app.schemas.route import RouteDeviationResponse
from app.schemas.telemetry import TelemetryReadingResponse, TripTrackResponse

router = APIRouter(prefix="/trips", tags=["telemetry"])

TripIdPath = Annotated[uuid.UUID, Path(description="Trip id.")]

#: Cap on trail points.  Above a few thousand, a browser map spends more time in
#: layout than the extra fidelity is worth, and the payload dominates load time.
MAX_TRACK_POINTS = 5000
DEFAULT_TRACK_POINTS = 2000


async def _authorize_trip(trip_id: uuid.UUID, scope, repository) -> None:  # noqa: ANN001
    """Confirm the caller owns the trip before reading its telemetry.

    Belt and braces: the telemetry queries are *also* tenant-scoped.  This check
    exists so that a foreign trip id returns a clean 404 instead of an empty
    result set — the empty set would be safe but would leave the client unable to
    distinguish "no data yet" from "not yours".
    """
    trip = await repository.get_in_scope(trip_id, scope)
    if trip is None:
        raise TenantAccessError("Trip not found.")


@router.get(
    "/{trip_id}/telemetry",
    response_model=PaginatedResponse[TelemetryReadingResponse],
    summary="Paginated telemetry readings for a trip",
    responses={404: {"model": ErrorResponse}},
)
async def list_trip_telemetry(
    trip_id: TripIdPath,
    scope: ScopeDep,
    trips: TripRepoDep,
    telemetry: TelemetryRepoDep,
    pagination: PaginationDep,
    since: Annotated[datetime | None, Query(description="Inclusive lower bound on recorded_at.")] = None,
    until: Annotated[datetime | None, Query(description="Inclusive upper bound on recorded_at.")] = None,
) -> PaginatedResponse[TelemetryReadingResponse]:
    await _authorize_trip(trip_id, scope, trips)
    page = await telemetry.list_for_trip(
        trip_id,
        scope,
        limit=pagination.limit,
        offset=pagination.offset,
        since=since,
        until=until,
    )
    return PaginatedResponse.build(
        [to_telemetry_reading(row) for row in page.items],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get(
    "/{trip_id}/track",
    response_model=TripTrackResponse,
    summary="GPS trail for a trip, downsampled for map rendering",
    responses={404: {"model": ErrorResponse}},
)
async def get_trip_track(
    trip_id: TripIdPath,
    scope: ScopeDep,
    trips: TripRepoDep,
    telemetry: TelemetryRepoDep,
    max_points: Annotated[
        int, Query(ge=2, le=MAX_TRACK_POINTS, description="Maximum trail points.")
    ] = DEFAULT_TRACK_POINTS,
) -> TripTrackResponse:
    """Stream the whole trail server-side, then decimate uniformly.

    Reading via the keyset-paginated stream keeps memory bounded to one batch
    even for a very long trip.  Decimation is uniform with both endpoints kept,
    so the drawn line still starts and ends where the trip did.

    Uniform decimation is the honest simple choice.  Douglas-Peucker would
    preserve shape better at the same point count, but it is O(n log n) with a
    recursive implementation on the request path, and the improvement is not
    visible at 2000 points on a screen-sized map. If the trail ever needs to be
    faithful at 200 points, that is when the algorithm changes — behind this
    same response shape.
    """
    await _authorize_trip(trip_id, scope, trips)

    rows: list = []
    async for batch in telemetry.stream_for_trip(trip_id, scope, batch_size=2000):
        rows.extend(batch)

    total = len(rows)
    downsampled = total > max_points
    if downsampled:
        step = total / (max_points - 1)
        indices = sorted({int(i * step) for i in range(max_points - 1)} | {total - 1})
        rows = [rows[i] for i in indices]

    return TripTrackResponse(
        trip_id=trip_id,
        points=[to_track_point(row) for row in rows],
        point_count=total,
        downsampled=downsampled,
    )


@router.get(
    "/{trip_id}/deviations",
    response_model=PaginatedResponse[RouteDeviationResponse],
    summary="Route-deviation episodes recorded during a trip",
    responses={404: {"model": ErrorResponse}},
)
async def list_trip_deviations(
    trip_id: TripIdPath,
    scope: ScopeDep,
    trips: TripRepoDep,
    deviations: DeviationRepoDep,
    pagination: PaginationDep,
) -> PaginatedResponse[RouteDeviationResponse]:
    await _authorize_trip(trip_id, scope, trips)
    page = await deviations.list_in_scope(
        scope, limit=pagination.limit, offset=pagination.offset, trip_id=trip_id
    )
    return PaginatedResponse.build(
        [to_deviation(row) for row in page.items],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
    )
