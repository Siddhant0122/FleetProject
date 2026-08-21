from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import Field

from app.domain.trips.state_machine import TripStatus
from app.schemas.common import ApiModel


class TripStartRequest(ApiModel):
    """Body for ``POST /vehicles/{vehicle_id}/trips/start``.

    ``planned_route_id`` is optional: a trip without a planned route is valid
    and simply has no deviation detection.  Requiring one would mean a fleet
    could not start moving until someone uploaded a KML, which is the wrong
    trade for an operational endpoint.
    """

    planned_route_id: uuid.UUID | None = None
    notes: str | None = Field(default=None, max_length=1024)


class TripCreateRequest(ApiModel):
    """Pre-create a trip in ``NOT_STARTED`` (dispatch assigns work ahead of time).

    This is the path that makes NOT_STARTED a reachable state rather than a
    decorative enum member; it is then started later via the start endpoint.
    """

    planned_route_id: uuid.UUID | None = None
    notes: str | None = Field(default=None, max_length=1024)


class TripStopRequest(ApiModel):
    notes: str | None = Field(default=None, max_length=1024)


class TripRouteAssignRequest(ApiModel):
    """Attach or change a trip's planned route.

    No ``organization_id``: the route's tenant must match the *trip's* tenant,
    which the service checks against the trip it loaded — not against anything
    the client sent.
    """

    planned_route_id: uuid.UUID


class TripVehicleSummary(ApiModel):
    id: uuid.UUID
    device_code: str
    name: str


class TripRouteSummary(ApiModel):
    id: uuid.UUID
    name: str
    point_count: int
    total_length_meters: float


class TripResponse(ApiModel):
    id: uuid.UUID
    organization_id: uuid.UUID
    vehicle_id: uuid.UUID
    planned_route_id: uuid.UUID | None
    status: TripStatus
    started_at: datetime | None
    ended_at: datetime | None
    notes: str | None
    created_at: datetime

    # Rolled-up counters, maintained on the ingestion path so reading a trip
    # list never aggregates over telemetry_readings.
    telemetry_count: int
    distance_meters: float
    deviation_count: int
    max_deviation_meters: float | None

    duration_seconds: float | None = Field(
        default=None,
        description="Elapsed time; live value for a RUNNING trip.",
    )
    deviation_threshold_meters: float = Field(
        description=(
            "The corridor width currently in effect, so a client can colour a "
            "GPS trail off-route without hardcoding the server's threshold. "
            "This is the *configured* value; each recorded deviation episode "
            "also carries the threshold that applied when it was detected, "
            "which is the authoritative number for historical episodes."
        )
    )
    vehicle: TripVehicleSummary | None = None
    planned_route: TripRouteSummary | None = None

    #: True when this response is the result of a retried request that found the
    #: work already done (see the idempotency section of the README).  Lets the
    #: UI say "already stopped" rather than showing a spurious success toast.
    idempotent_replay: bool = False
