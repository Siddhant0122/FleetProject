"""ORM -> DTO conversion.

Centralised so that a field is exposed (or not) in exactly one place.  When the
mapping is duplicated across routes, the failure mode is not a crash: one
endpoint quietly starts returning a field another endpoint hides, and nobody
notices until it is a disclosure.

These are plain functions rather than methods on the schemas because the mapping
sometimes needs values the ORM row does not carry — derived presence, a computed
duration, a config-dependent MQTT topic. A ``from_orm``-style classmethod would
have to reach for global state to get those.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from app.core.config import get_settings
from app.domain.users.roles import Role, permissions_for
from app.models.alert import Alert
from app.models.organization import Organization
from app.models.planned_route import PlannedRoute
from app.models.route_deviation import RouteDeviation
from app.models.telemetry import TelemetryReadingRow
from app.models.trip import Trip
from app.models.user import User
from app.schemas.alert import AlertResponse
from app.schemas.auth import CurrentUserResponse
from app.schemas.organization import OrganizationResponse, OrganizationSummaryResponse
from app.schemas.route import (
    RouteBoundingBox,
    RouteCoordinate,
    RouteDetailResponse,
    RouteDeviationResponse,
    RouteResponse,
)
from app.schemas.telemetry import TelemetryReadingResponse, TripTrackPoint
from app.schemas.trip import (
    TripResponse,
    TripRouteSummary,
    TripVehicleSummary,
)
from app.schemas.user import UserCreatedResponse, UserResponse
from app.schemas.vehicle import VehiclePositionResponse, VehicleResponse
from app.services.trip_service import TripService
from app.services.vehicle_service import VehicleView


# --------------------------------------------------------------------------- #
# Identity
# --------------------------------------------------------------------------- #
def to_current_user(user: User, organization_name: str | None) -> CurrentUserResponse:
    role = Role(user.role)
    return CurrentUserResponse(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        role=role,
        organization_id=user.organization_id,
        organization_name=organization_name,
        # Sent so the UI can hide controls the caller cannot use.  The backend
        # re-checks every permission on every request, so a client that ignores
        # this list gains nothing — it just gets 403s.
        permissions=sorted(permissions_for(role), key=lambda p: p.value),
        receives_alerts=user.receives_alerts,
        last_login_at=user.last_login_at,
    )


def to_user(user: User) -> UserResponse:
    return UserResponse(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        role=Role(user.role),
        organization_id=user.organization_id,
        is_active=user.is_active,
        receives_alerts=user.receives_alerts,
        last_login_at=user.last_login_at,
        created_at=user.created_at,
    )


def to_created_user(user: User, generated_password: str | None) -> UserCreatedResponse:
    return UserCreatedResponse(
        **to_user(user).model_dump(), generated_password=generated_password
    )


# --------------------------------------------------------------------------- #
# Organizations
# --------------------------------------------------------------------------- #
def to_organization(organization: Organization) -> OrganizationResponse:
    return OrganizationResponse(
        id=organization.id,
        name=organization.name,
        slug=organization.slug,
        contact_email=organization.contact_email,
        is_active=organization.is_active,
        created_at=organization.created_at,
        updated_at=organization.updated_at,
    )


def to_organization_summary(
    organization: Organization, counts: dict[str, int]
) -> OrganizationSummaryResponse:
    return OrganizationSummaryResponse(
        **to_organization(organization).model_dump(),
        user_count=counts.get("user_count", 0),
        vehicle_count=counts.get("vehicle_count", 0),
        active_trip_count=counts.get("active_trip_count", 0),
    )


# --------------------------------------------------------------------------- #
# Vehicles
# --------------------------------------------------------------------------- #
def to_vehicle(view: VehicleView) -> VehicleResponse:
    vehicle = view.vehicle
    position = None
    if (
        vehicle.last_latitude is not None
        and vehicle.last_longitude is not None
        and vehicle.last_seen_at is not None
    ):
        position = VehiclePositionResponse(
            latitude=vehicle.last_latitude,
            longitude=vehicle.last_longitude,
            recorded_at=vehicle.last_seen_at,
        )
    return VehicleResponse(
        id=vehicle.id,
        organization_id=vehicle.organization_id,
        device_code=vehicle.device_code,
        name=vehicle.name,
        make=vehicle.make,
        model=vehicle.model,
        license_plate=vehicle.license_plate,
        is_active=vehicle.is_active,
        created_at=vehicle.created_at,
        presence=view.presence,
        last_seen_at=vehicle.last_seen_at,
        seconds_since_seen=view.seconds_since_seen,
        last_position=position,
        active_trip_id=view.active_trip_id,
        telemetry_topic=view.telemetry_topic,
    )


# --------------------------------------------------------------------------- #
# Trips
# --------------------------------------------------------------------------- #
def to_trip(
    trip: Trip,
    *,
    include_relations: bool = True,
    idempotent_replay: bool = False,
    now: datetime | None = None,
    deviation_threshold_meters: float | None = None,
) -> TripResponse:
    """Map a trip.

    ``include_relations`` guards against touching ``trip.vehicle`` /
    ``trip.planned_route`` when they were not eager-loaded — under the async
    session a lazy load raises rather than silently issuing a query, so this
    flag is the difference between a working endpoint and a 500.
    """
    vehicle_summary = None
    route_summary = None
    if include_relations:
        loaded = trip.__dict__
        vehicle = loaded.get("vehicle")
        if vehicle is not None:
            vehicle_summary = TripVehicleSummary(
                id=vehicle.id, device_code=vehicle.device_code, name=vehicle.name
            )
        route = loaded.get("planned_route")
        if route is not None:
            route_summary = TripRouteSummary(
                id=route.id,
                name=route.name,
                point_count=route.point_count,
                total_length_meters=route.total_length_meters,
            )

    return TripResponse(
        id=trip.id,
        organization_id=trip.organization_id,
        vehicle_id=trip.vehicle_id,
        planned_route_id=trip.planned_route_id,
        status=trip.status_enum,
        started_at=trip.started_at,
        ended_at=trip.ended_at,
        notes=trip.notes,
        created_at=trip.created_at,
        telemetry_count=trip.telemetry_count,
        distance_meters=round(trip.distance_meters, 2),
        deviation_count=trip.deviation_count,
        max_deviation_meters=(
            round(trip.max_deviation_meters, 1)
            if trip.max_deviation_meters is not None
            else None
        ),
        duration_seconds=TripService.duration_seconds(trip, now),
        deviation_threshold_meters=(
            deviation_threshold_meters
            if deviation_threshold_meters is not None
            else get_settings().DEVIATION_THRESHOLD_METERS
        ),
        vehicle=vehicle_summary,
        planned_route=route_summary,
        idempotent_replay=idempotent_replay,
    )


# --------------------------------------------------------------------------- #
# Telemetry
# --------------------------------------------------------------------------- #
def to_telemetry_reading(row: TelemetryReadingRow) -> TelemetryReadingResponse:
    return TelemetryReadingResponse(
        id=row.id,
        trip_id=row.trip_id,
        vehicle_id=row.vehicle_id,
        latitude=row.latitude,
        longitude=row.longitude,
        temperature_c=row.temperature_c,
        humidity_pct=row.humidity_pct,
        dew_point_c=row.dew_point_c,
        elevation_m=row.elevation_m,
        route_distance_meters=row.route_distance_meters,
        recorded_at=row.recorded_at,
        ingested_at=row.ingested_at,
    )


def to_track_point(row: TelemetryReadingRow) -> TripTrackPoint:
    return TripTrackPoint(
        latitude=row.latitude,
        longitude=row.longitude,
        recorded_at=row.recorded_at,
        route_distance_meters=row.route_distance_meters,
    )


# --------------------------------------------------------------------------- #
# Routes and deviations
# --------------------------------------------------------------------------- #
def to_route(route: PlannedRoute) -> RouteResponse:
    return RouteResponse(
        id=route.id,
        organization_id=route.organization_id,
        name=route.name,
        description=route.description,
        source_filename=route.source_filename,
        source_format=route.source_format,
        point_count=route.point_count,
        total_length_meters=round(route.total_length_meters, 1),
        bbox=RouteBoundingBox(**route.bbox),
        created_by_user_id=route.created_by_user_id,
        created_at=route.created_at,
    )


def to_route_detail(
    route: PlannedRoute,
    coordinates: list[tuple[float, float]],
    truncated: bool,
) -> RouteDetailResponse:
    return RouteDetailResponse(
        **to_route(route).model_dump(),
        coordinates=[
            RouteCoordinate(latitude=lat, longitude=lon) for lat, lon in coordinates
        ],
        coordinates_truncated=truncated,
    )


def to_deviation(deviation: RouteDeviation) -> RouteDeviationResponse:
    duration = None
    if deviation.resolved_at is not None:
        started = _aware(deviation.detected_at)
        ended = _aware(deviation.resolved_at)
        duration = max(0.0, (ended - started).total_seconds())
    return RouteDeviationResponse(
        id=deviation.id,
        organization_id=deviation.organization_id,
        trip_id=deviation.trip_id,
        vehicle_id=deviation.vehicle_id,
        planned_route_id=deviation.planned_route_id,
        detected_at=deviation.detected_at,
        resolved_at=deviation.resolved_at,
        threshold_meters=deviation.threshold_meters,
        detected_distance_meters=round(deviation.detected_distance_meters, 1),
        max_distance_meters=round(deviation.max_distance_meters, 1),
        detected_latitude=deviation.detected_latitude,
        detected_longitude=deviation.detected_longitude,
        is_open=deviation.resolved_at is None,
        duration_seconds=duration,
    )


# --------------------------------------------------------------------------- #
# Alerts
# --------------------------------------------------------------------------- #
def to_alert(alert: Alert) -> AlertResponse:
    return AlertResponse(
        id=alert.id,
        organization_id=alert.organization_id,
        alert_type=alert.alert_type,
        severity=alert.severity,
        title=alert.title,
        message=alert.message,
        vehicle_id=alert.vehicle_id,
        trip_id=alert.trip_id,
        route_deviation_id=alert.route_deviation_id,
        context=alert.context or {},
        delivery_status=alert.delivery_status,
        delivery_attempts=alert.delivery_attempts,
        delivered_at=alert.delivered_at,
        created_at=alert.created_at,
    )


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def uuid_or_none(value: str | None) -> uuid.UUID | None:
    return uuid.UUID(value) if value else None
