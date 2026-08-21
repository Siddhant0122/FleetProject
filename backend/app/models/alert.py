from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.domain.alerts.types import AlertDeliveryStatus
from app.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin


class Alert(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """A notification-worthy event, plus the state of its email delivery.

    The alert row is created **inside the telemetry transaction** that detected
    the condition, and the email is queued separately.  That ordering is
    deliberate: it makes the alert an atomic consequence of the detection (it
    cannot be lost if the mail system is down), and it keeps SMTP — a network
    call with a multi-second worst case — out of the ingestion path entirely.

    ``delivery_status`` on the row means an operator can answer "did the customer
    actually get told?" from the dashboard rather than from mail-server logs.
    ``SUPPRESSED`` is a first-class outcome, not a missing record: the alert
    happened and is visible in-app, we deliberately did not email because of the
    cooldown.  Recording that is what makes the dedup policy auditable instead
    of looking like dropped alerts.
    """

    __tablename__ = "alerts"
    __table_args__ = (
        CheckConstraint(
            "alert_type IN ('ROUTE_DEVIATION', 'ROUTE_RETURN', 'VEHICLE_OFFLINE')",
            name="ck_alerts_type_valid",
        ),
        CheckConstraint(
            "severity IN ('INFO', 'WARNING', 'CRITICAL')",
            name="ck_alerts_severity_valid",
        ),
        CheckConstraint(
            "delivery_status IN ('PENDING', 'NOT_APPLICABLE', 'SENT', 'FAILED', 'SUPPRESSED')",
            name="ck_alerts_delivery_status_valid",
        ),
        # The alerts feed: "my organization's alerts, newest first".  DESC is
        # declared so the index order matches the query's ORDER BY exactly.
        Index(
            "ix_alerts_organization_id_created_at",
            "organization_id",
            text("created_at DESC"),
        ),
        Index("ix_alerts_trip_id", "trip_id"),
        Index("ix_alerts_vehicle_id_created_at", "vehicle_id", "created_at"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
    )
    alert_type: Mapped[str] = mapped_column(String(32), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    message: Mapped[str] = mapped_column(String(2048), nullable=False)

    vehicle_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("vehicles.id", ondelete="CASCADE"), nullable=True
    )
    trip_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("trips.id", ondelete="CASCADE"), nullable=True
    )
    route_deviation_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("route_deviations.id", ondelete="CASCADE"),
        nullable=True,
    )

    #: Structured payload for the email template and the UI detail panel.
    context: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default="{}"
    )

    delivery_status: Mapped[str] = mapped_column(
        String(24), nullable=False, server_default=AlertDeliveryStatus.PENDING.value
    )
    delivery_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    delivered_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    delivery_error: Mapped[str | None] = mapped_column(String(1024), nullable=True)

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Alert {self.alert_type} org={self.organization_id}>"
