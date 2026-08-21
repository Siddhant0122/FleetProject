"""Alert taxonomy and delivery bookkeeping states."""

from __future__ import annotations

from enum import Enum


class AlertType(str, Enum):
    ROUTE_DEVIATION = "ROUTE_DEVIATION"
    ROUTE_RETURN = "ROUTE_RETURN"
    VEHICLE_OFFLINE = "VEHICLE_OFFLINE"


class AlertSeverity(str, Enum):
    INFO = "INFO"
    WARNING = "WARNING"
    CRITICAL = "CRITICAL"


class AlertDeliveryStatus(str, Enum):
    """Lifecycle of the *email* attached to an alert.

    The alert row is created inside the telemetry transaction and is
    immediately visible in the dashboard; the email is delivered
    asynchronously.  Keeping the delivery state on the alert means an operator
    can see "we detected this, and the email is still queued / bounced" instead
    of having to correlate logs.
    """

    PENDING = "PENDING"
    NOT_APPLICABLE = "NOT_APPLICABLE"  # in-app only, no recipients configured
    SENT = "SENT"
    FAILED = "FAILED"
    SUPPRESSED = "SUPPRESSED"  # within the dedup cooldown window
