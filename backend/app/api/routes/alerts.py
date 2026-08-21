"""Alert feed."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Path, Query

from app.api.dependencies import (
    AlertRepoDep,
    DeviationRepoDep,
    PaginationDep,
    ScopeDep,
    ScopedOrgDep,
)
from app.api.mappers import to_alert, to_deviation
from app.core.exceptions import TenantAccessError
from app.domain.alerts.types import AlertSeverity, AlertType
from app.schemas.alert import AlertResponse
from app.schemas.common import ErrorResponse, PaginatedResponse
from app.schemas.route import RouteDeviationResponse

router = APIRouter(tags=["alerts"])


@router.get(
    "/alerts",
    response_model=PaginatedResponse[AlertResponse],
    summary="List alerts in scope, newest first",
)
async def list_alerts(
    scope: ScopedOrgDep,
    repository: AlertRepoDep,
    pagination: PaginationDep,
    alert_type: Annotated[AlertType | None, Query()] = None,
    severity: Annotated[AlertSeverity | None, Query()] = None,
    vehicle_id: Annotated[uuid.UUID | None, Query()] = None,
    trip_id: Annotated[uuid.UUID | None, Query()] = None,
    since: Annotated[datetime | None, Query(description="Only alerts at or after this time.")] = None,
) -> PaginatedResponse[AlertResponse]:
    """The alerts feed.

    ``delivery_status`` is included in each row on purpose: an operator needs to
    distinguish "we emailed you" from "we deliberately suppressed the email
    because of the cooldown" from "the send failed".  Without it, the dedup
    policy is indistinguishable from lost alerts.
    """
    page = await repository.list_in_scope(
        scope,
        limit=pagination.limit,
        offset=pagination.offset,
        alert_type=alert_type,
        severity=severity,
        vehicle_id=vehicle_id,
        trip_id=trip_id,
        since=since,
    )
    return PaginatedResponse.build(
        [to_alert(alert) for alert in page.items],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get(
    "/alerts/{alert_id}",
    response_model=AlertResponse,
    summary="Read one alert",
    responses={404: {"model": ErrorResponse}},
)
async def get_alert(
    alert_id: Annotated[uuid.UUID, Path()],
    scope: ScopeDep,
    repository: AlertRepoDep,
) -> AlertResponse:
    alert = await repository.get_in_scope(alert_id, scope)
    if alert is None:
        raise TenantAccessError("Alert not found.")
    return to_alert(alert)


@router.get(
    "/deviations",
    response_model=PaginatedResponse[RouteDeviationResponse],
    summary="List route-deviation episodes in scope",
)
async def list_deviations(
    scope: ScopedOrgDep,
    repository: DeviationRepoDep,
    pagination: PaginationDep,
    open_only: Annotated[
        bool, Query(description="Only episodes that have not been resolved.")
    ] = False,
) -> PaginatedResponse[RouteDeviationResponse]:
    """Deviation *episodes*, as distinct from alerts.

    One episode spans a whole excursion (open while ongoing, with a growing
    ``max_distance_meters``); alerts are the notifications raised about it.  The
    dashboard uses this to answer "which vehicles are off route right now?" with
    ``open_only=true``, which is a different question from "what have we been
    told about recently".
    """
    page = await repository.list_in_scope(
        scope,
        limit=pagination.limit,
        offset=pagination.offset,
        open_only=open_only,
    )
    return PaginatedResponse.build(
        [to_deviation(row) for row in page.items],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
    )
