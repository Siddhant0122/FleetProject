from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:  # pragma: no cover
    from app.models.organization import Organization
    from app.models.trip import Trip


class Vehicle(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """A tracked asset belonging to exactly one organization.

    Two identifiers, on purpose:

    * ``id`` (UUID) — what MQTT topics and API paths use.  Opaque, so a public
      broker topic reveals nothing and cannot be guessed for another tenant.
    * ``device_code`` — the human/fleet identifier ("TRK-014").  Unique *within*
      an organization, not globally: two customers may both run a "TRK-014", and
      a global unique constraint on it would leak the existence of other
      tenants' assets through 409 responses.

    Denormalised presence fields (``last_seen_at``, ``last_latitude``,
    ``last_longitude``, ``last_telemetry_at``) exist so the fleet list and the
    initial live-map render are one indexed read of ``vehicles`` instead of a
    correlated "latest telemetry row per vehicle" query over the largest table
    in the schema.  They are written in the *same transaction* as the telemetry
    insert, so they can never disagree with the log; the log stays the source of
    truth and these are a cache with a transactional guarantee.
    """

    __tablename__ = "vehicles"
    __table_args__ = (
        UniqueConstraint(
            "organization_id", "device_code", name="uq_vehicles_org_device_code"
        ),
        CheckConstraint(
            "last_latitude IS NULL OR (last_latitude BETWEEN -90 AND 90)",
            name="ck_vehicles_last_latitude_range",
        ),
        CheckConstraint(
            "last_longitude IS NULL OR (last_longitude BETWEEN -180 AND 180)",
            name="ck_vehicles_last_longitude_range",
        ),
        CheckConstraint(
            "length(trim(name)) > 0", name="ck_vehicles_name_not_blank"
        ),
        # The fleet-list query: every read is tenant-scoped, so
        # organization_id is the leading column of the covering index.
        Index("ix_vehicles_organization_id_name", "organization_id", "name"),
        # "who is online right now" — tenant-scoped, ordered by heartbeat.
        Index(
            "ix_vehicles_organization_id_last_seen_at",
            "organization_id",
            "last_seen_at",
        ),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
    )
    device_code: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    make: Mapped[str | None] = mapped_column(String(128), nullable=True)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    license_plate: Mapped[str | None] = mapped_column(String(32), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")

    # --- presence cache (see class docstring) ---------------------------- #
    last_seen_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_latitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_longitude: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_speed_kph: Mapped[float | None] = mapped_column(Float, nullable=True)

    organization: Mapped["Organization"] = relationship(back_populates="vehicles")
    trips: Mapped[list["Trip"]] = relationship(
        back_populates="vehicle", cascade="all, delete-orphan", passive_deletes=True
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Vehicle {self.device_code} org={self.organization_id}>"
