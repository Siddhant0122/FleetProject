from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin


class RouteDeviation(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One *episode* of a vehicle being off its planned route.

    An episode, not an event: a vehicle 2 km off route for 40 minutes produces
    one row that spans the whole excursion (``resolved_at IS NULL`` while it is
    ongoing, ``max_distance_meters`` growing as it worsens), not one row per
    telemetry point.  That is what makes the alerts-per-trip count meaningful
    and the alerts table small.

    ``uq_route_deviations_one_open_per_trip`` — a partial unique index on
    ``trip_id WHERE resolved_at IS NULL`` — is the same technique as the
    one-active-trip index on ``trips``.  Telemetry for one trip can be processed
    by several concurrent processors (they are only ordered per-MQTT-topic, not
    globally), so two of them could both observe "state is ON_ROUTE, distance is
    over threshold" and both try to open an episode.  The index makes the second
    one fail, and the processor treats that failure as "someone else already
    opened it" — which is exactly right, and needs no distributed lock.
    """

    __tablename__ = "route_deviations"
    __table_args__ = (
        CheckConstraint(
            "max_distance_meters >= threshold_meters",
            name="ck_route_deviations_distance_over_threshold",
        ),
        CheckConstraint(
            "resolved_at IS NULL OR resolved_at >= detected_at",
            name="ck_route_deviations_resolved_after_detected",
        ),
        Index(
            "uq_route_deviations_one_open_per_trip",
            "trip_id",
            unique=True,
            postgresql_where=text("resolved_at IS NULL"),
        ),
        Index(
            "ix_route_deviations_organization_id_detected_at",
            "organization_id",
            "detected_at",
        ),
        Index("ix_route_deviations_trip_id_detected_at", "trip_id", "detected_at"),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
    )
    trip_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("trips.id", ondelete="CASCADE"), nullable=False
    )
    vehicle_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("vehicles.id", ondelete="CASCADE"),
        nullable=False,
    )
    planned_route_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("planned_routes.id", ondelete="SET NULL"),
        nullable=True,
    )

    detected_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    resolved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    threshold_meters: Mapped[float] = mapped_column(Float, nullable=False)
    #: Distance at the moment the episode opened.
    detected_distance_meters: Mapped[float] = mapped_column(Float, nullable=False)
    #: Worst distance seen during the episode; monotonically increasing.
    max_distance_meters: Mapped[float] = mapped_column(Float, nullable=False)

    detected_latitude: Mapped[float] = mapped_column(Float, nullable=False)
    detected_longitude: Mapped[float] = mapped_column(Float, nullable=False)

    @property
    def is_open(self) -> bool:
        return self.resolved_at is None

    def __repr__(self) -> str:  # pragma: no cover
        state = "open" if self.is_open else "resolved"
        return f"<RouteDeviation trip={self.trip_id} {state}>"
