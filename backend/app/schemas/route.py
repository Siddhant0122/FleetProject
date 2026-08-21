from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import Field

from app.schemas.common import ApiModel


class RouteCoordinate(ApiModel):
    """Named fields, not a positional pair.

    KML and GeoJSON are ``[lon, lat]``; most mapping APIs and every human are
    ``lat, lon``.  Every transposed-coordinate bug in history comes from a
    positional array crossing a boundary, so the wire format is explicit and the
    ordering convention stays confined to the storage layer.
    """

    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)


class RouteBoundingBox(ApiModel):
    min_lon: float
    min_lat: float
    max_lon: float
    max_lat: float


class RouteResponse(ApiModel):
    id: uuid.UUID
    organization_id: uuid.UUID
    name: str
    description: str | None
    source_filename: str | None
    source_format: str
    point_count: int
    total_length_meters: float
    bbox: RouteBoundingBox
    created_by_user_id: uuid.UUID | None
    created_at: datetime


class RouteDetailResponse(RouteResponse):
    """Route plus geometry, for drawing.

    Geometry is only ever returned by the single-route endpoint (never by the
    list) and is capped by ``max_points`` — a client asking for 40 routes does
    not accidentally request 800 000 coordinates.
    """

    coordinates: list[RouteCoordinate]
    coordinates_truncated: bool = False


class RouteUploadResponse(ApiModel):
    route: RouteResponse
    warnings: list[str] = Field(
        default_factory=list,
        description=(
            "Non-fatal parse observations (duplicate points collapsed, "
            "altitude ignored, multiple placemarks merged). Surfaced rather "
            "than hidden so a user can tell whether the file was understood "
            "the way they intended."
        ),
    )


class RouteDeviationResponse(ApiModel):
    id: uuid.UUID
    organization_id: uuid.UUID
    trip_id: uuid.UUID
    vehicle_id: uuid.UUID
    planned_route_id: uuid.UUID | None
    detected_at: datetime
    resolved_at: datetime | None
    threshold_meters: float
    detected_distance_meters: float
    max_distance_meters: float
    detected_latitude: float
    detected_longitude: float
    is_open: bool
    duration_seconds: float | None = None
