from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from app.domain.alerts.types import AlertDeliveryStatus, AlertSeverity, AlertType
from app.schemas.common import ApiModel


class AlertResponse(ApiModel):
    id: uuid.UUID
    organization_id: uuid.UUID
    alert_type: AlertType
    severity: AlertSeverity
    title: str
    message: str
    vehicle_id: uuid.UUID | None
    trip_id: uuid.UUID | None
    route_deviation_id: uuid.UUID | None
    context: dict[str, Any]
    #: Exposed so an operator can see that an alert was raised but the email was
    #: suppressed by the cooldown, rather than concluding the system failed.
    delivery_status: AlertDeliveryStatus
    delivery_attempts: int
    delivered_at: datetime | None
    created_at: datetime
