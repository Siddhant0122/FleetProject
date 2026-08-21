from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import Field

from app.schemas.common import ApiModel


class TelemetryReadingResponse(ApiModel):
    id: int
    trip_id: uuid.UUID
    vehicle_id: uuid.UUID
    latitude: float
    longitude: float
    temperature_c: float
    humidity_pct: float
    dew_point_c: float
    elevation_m: float
    route_distance_meters: float | None
    recorded_at: datetime
    ingested_at: datetime


class TripTrackPoint(ApiModel):
    """One point of the GPS trail.

    A deliberately minimal shape.  A 20 000-point trail rendered as the full
    reading DTO is ~4 MB of JSON; as this it is ~600 KB.  The map needs position,
    time and the deviation colour — nothing else — so that is what the trail
    endpoint sends.
    """

    latitude: float
    longitude: float
    recorded_at: datetime
    route_distance_meters: float | None = None


class TripTrackResponse(ApiModel):
    trip_id: uuid.UUID
    points: list[TripTrackPoint]
    point_count: int
    downsampled: bool = Field(
        description=(
            "True when the trail was decimated to fit max_points. "
            "Set so the client can say 'showing a simplified trail' rather "
            "than silently displaying a lossy path."
        )
    )


class LiveTelemetryEvent(ApiModel):
    """The WebSocket / Redis message envelope.

    This is a *published contract*: the telemetry processor produces it, Redis
    carries it verbatim, the WebSocket manager forwards it, and the React client
    parses it.  Four components agreeing on a shape is exactly the situation that
    needs a schema rather than an ad-hoc dict.

    ``organization_id`` travels with the event so the WebSocket layer can assert
    that what it is about to write to a socket matches that socket's tenant — a
    second check behind per-tenant channel subscription.  Belt and braces on the
    one boundary where a mistake means cross-tenant data disclosure.
    """

    type: str = "telemetry"
    organization_id: uuid.UUID
    vehicle_id: uuid.UUID
    trip_id: uuid.UUID
    message_id: uuid.UUID
    latitude: float
    longitude: float
    temperature_c: float
    humidity_pct: float
    dew_point_c: float
    elevation_m: float
    route_distance_meters: float | None = None
    off_route: bool = False
    recorded_at: datetime


class LiveAlertEvent(ApiModel):
    """Pushed on the same socket so a deviation appears without a refetch."""

    type: str = "alert"
    organization_id: uuid.UUID
    alert_id: uuid.UUID
    alert_type: str
    severity: str
    title: str
    message: str
    vehicle_id: uuid.UUID | None = None
    trip_id: uuid.UUID | None = None
    created_at: datetime


class LiveTripEvent(ApiModel):
    """Trip start/stop, so other viewers' dashboards stay in sync."""

    type: str = "trip"
    organization_id: uuid.UUID
    trip_id: uuid.UUID
    vehicle_id: uuid.UUID
    status: str
    occurred_at: datetime
