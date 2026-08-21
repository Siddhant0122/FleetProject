from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.domain.trips.state_machine import TripStatus
from app.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:  # pragma: no cover
    from app.models.planned_route import PlannedRoute
    from app.models.vehicle import Vehicle


class Trip(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """A single journey of one vehicle.

    ==========================================================================
    THE CONCURRENCY GUARANTEE
    ==========================================================================
    ``uq_trips_one_active_per_vehicle`` is a **partial unique index**:

        CREATE UNIQUE INDEX uq_trips_one_active_per_vehicle
            ON trips (vehicle_id) WHERE status = 'RUNNING';

    It is the reason two concurrent "start trip" requests cannot both succeed.
    The distinction the brief asks for, concretely:

    *Application-level check* — ``SELECT ... WHERE status='RUNNING'`` followed by
    ``INSERT``.  Under READ COMMITTED two transactions can run that SELECT
    simultaneously, both see no active trip, and both insert.  The check is a
    read of a snapshot; nothing prevents the state from changing between the
    read and the write.  Adding ``SELECT ... FOR UPDATE`` on the *trips* rows
    does not help either, because you cannot lock rows that do not exist yet.

    *Database-level guarantee* — this index.  The second INSERT blocks on the
    index entry and then fails with a unique violation, no matter how many API
    replicas, worker processes, or retry loops are involved. It is also immune
    to a future code path that forgets the check.

    Both mechanisms are used together (see ``services/trip_service.py``): a
    ``SELECT ... FOR UPDATE`` on the *vehicle* row serialises the common case so
    the loser waits instead of erroring, and this index is the correctness
    backstop that turns an impossible state into a caught ``IntegrityError`` ->
    ``DuplicateActiveTripError`` (HTTP 409).  ``tests/concurrency/`` proves it.

    Note the index is partial: it constrains only RUNNING rows, so a vehicle may
    accumulate unlimited COMPLETED trips and multiple pre-created NOT_STARTED
    ones.  A full ``UNIQUE(vehicle_id)`` would allow exactly one trip ever.
    """

    __tablename__ = "trips"
    __table_args__ = (
        CheckConstraint(
            "status IN ('NOT_STARTED', 'RUNNING', 'COMPLETED', 'CANCELLED')",
            name="ck_trips_status_valid",
        ),
        # Timestamps must agree with the state machine.  These CHECKs make the
        # illegal combinations (a RUNNING trip with an end time, a COMPLETED
        # trip that never started) unstorable rather than merely unlikely.
        CheckConstraint(
            "(status = 'NOT_STARTED' AND started_at IS NULL AND ended_at IS NULL) OR "
            "(status = 'RUNNING'     AND started_at IS NOT NULL AND ended_at IS NULL) OR "
            "(status = 'COMPLETED'   AND started_at IS NOT NULL AND ended_at IS NOT NULL) OR "
            "(status = 'CANCELLED'   AND ended_at IS NOT NULL)",
            name="ck_trips_status_timestamps",
        ),
        CheckConstraint(
            "ended_at IS NULL OR started_at IS NULL OR ended_at >= started_at",
            name="ck_trips_end_after_start",
        ),
        # --- the concurrency guarantee ---------------------------------- #
        Index(
            "uq_trips_one_active_per_vehicle",
            "vehicle_id",
            unique=True,
            postgresql_where=text("status = 'RUNNING'"),
        ),
        # Trip history for a vehicle, newest first (the vehicle detail page).
        Index("ix_trips_vehicle_id_started_at", "vehicle_id", "started_at"),
        # Tenant-wide trip list + the "active trips" dashboard panel.  Leading
        # organization_id because every read is tenant-scoped.
        Index("ix_trips_organization_id_started_at", "organization_id", "started_at"),
        Index(
            "ix_trips_organization_id_status",
            "organization_id",
            "status",
        ),
        # Hot lookup on the telemetry path: "the RUNNING trip for this vehicle",
        # executed once per ingested message.  Partial, so the index stays tiny
        # (one row per busy vehicle) and hot in cache regardless of history size.
        Index(
            "ix_trips_vehicle_id_running",
            "vehicle_id",
            postgresql_where=text("status = 'RUNNING'"),
        ),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
    )
    # organization_id is denormalised onto trips (it is derivable through
    # vehicle_id) so that every tenant-scoped query and every authorization
    # check is a single-table predicate.  Requiring a join to vehicles in order
    # to know who owns a trip would make it easy to write a query that forgets
    # the join — i.e. a tenant leak.  The FK on vehicle_id plus the service
    # layer keep the two consistent; they are written together, atomically.
    vehicle_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("vehicles.id", ondelete="CASCADE"),
        nullable=False,
    )
    planned_route_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        # A route may be retired while historic trips still reference it; keep
        # the trip and forget the plan rather than deleting journey history.
        ForeignKey("planned_routes.id", ondelete="SET NULL"),
        nullable=True,
    )

    status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=TripStatus.NOT_STARTED.value
    )
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    ended_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    started_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    ended_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    notes: Mapped[str | None] = mapped_column(String(1024), nullable=True)

    # --- rolled-up summary, maintained on the telemetry path ------------- #
    # Written in the same transaction as each telemetry insert.  This is the
    # difference between the trip-history list costing one index scan and
    # costing a COUNT/aggregate over the largest table per row rendered.
    telemetry_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    distance_meters: Mapped[float] = mapped_column(
        Float, nullable=False, server_default="0"
    )
    deviation_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    max_deviation_meters: Mapped[float | None] = mapped_column(Float, nullable=True)

    vehicle: Mapped["Vehicle"] = relationship(back_populates="trips")
    planned_route: Mapped["PlannedRoute | None"] = relationship()

    @property
    def status_enum(self) -> TripStatus:
        return TripStatus(self.status)

    @property
    def is_running(self) -> bool:
        return self.status == TripStatus.RUNNING.value

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Trip {self.id} vehicle={self.vehicle_id} status={self.status}>"
