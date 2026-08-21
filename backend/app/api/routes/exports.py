"""CSV export.

Authorization happens *before* the first byte is streamed.  That ordering is not
stylistic: once a streaming response has begun, the status line and headers are
already on the wire, so a 404 raised mid-stream is impossible — the client would
receive a 200 with a truncated body.  So the trip is resolved and authorized
first, and only then does the generator start.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Path
from fastapi.responses import StreamingResponse

from app.api.dependencies import ExportServiceDep, PrincipalDep, ScopeDep
from app.api.middleware.rate_limit import RateLimitBuckets, user_rate_limit
from app.schemas.common import ErrorResponse

router = APIRouter(prefix="/trips", tags=["exports"])


@router.get(
    "/{trip_id}/export",
    summary="Export a trip's telemetry as CSV",
    response_class=StreamingResponse,
    responses={
        200: {
            "content": {"text/csv": {}},
            "description": "Streaming CSV of the trip's telemetry.",
        },
        404: {"model": ErrorResponse, "description": "Trip not in your organization."},
        429: {"model": ErrorResponse},
    },
    # A tighter budget than ordinary writes: each export can read hundreds of
    # thousands of rows, so it is the endpoint most able to hurt the database.
    dependencies=[Depends(user_rate_limit(RateLimitBuckets.EXPORT))],
)
async def export_trip_csv(
    trip_id: Annotated[uuid.UUID, Path(description="Trip id.")],
    principal: PrincipalDep,
    scope: ScopeDep,
    service: ExportServiceDep,
) -> StreamingResponse:
    """Stream a trip's readings as CSV.

    Tenant isolation on this endpoint has two independent barriers, because it
    is the one place that emits raw customer data in bulk:

    1. the trip is loaded through ``TenantScope`` — a guessed id from another
       organization is a 404 before any telemetry is touched;
    2. the row query is *also* tenant-scoped, so even a bug in step 1 could not
       stream another tenant's readings.
    """
    trip = await service.resolve_trip(
        principal=principal, scope=scope, trip_id=trip_id
    )
    filename = service.filename_for(trip)

    return StreamingResponse(
        service.stream_csv(trip=trip, scope=scope),
        media_type="text/csv; charset=utf-8",
        headers={
            # The filename is built from ids and timestamps only, never from
            # user text, so it cannot carry a header-injection payload.
            "Content-Disposition": f'attachment; filename="{filename}"',
            # Exports contain customer location data; keep them out of shared
            # caches and out of the browser's disk cache.
            "Cache-Control": "no-store, private",
            # Tell the browser not to sniff a different type out of CSV content.
            "X-Content-Type-Options": "nosniff",
        },
    )
