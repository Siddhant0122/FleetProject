from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    CheckConstraint,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.domain.routes.geometry import RouteGeometry
from app.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:  # pragma: no cover
    from app.models.organization import Organization


class PlannedRoute(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """A parsed, validated route polyline owned by one organization.

    Storage choice: metadata in columns, geometry in a ``JSONB`` array of
    ``[lon, lat]`` pairs.

    * Why not a child ``route_points`` table — a 20 000-vertex route would
      become 20 000 rows that are *only ever* read all-at-once, so the
      normalisation buys nothing and costs a join plus 20 000 row headers.
    * Why not PostGIS ``geography(LINESTRING)`` — see
      ``domain/routes/geometry.py``; the single distance query we need is exact
      and fast in Python, and PostGIS is an extension many managed tiers gate.
      The migration path is additive if that changes.
    * Why JSONB and not TEXT — JSONB is validated on write (a corrupt geometry
      cannot be stored) and queryable if we later want e.g. ``jsonb_array_length``
      in a report.

    Derived scalars (``point_count``, ``total_length_meters``, ``bbox``) are
    computed once at upload and stored, because every subsequent read wants them
    and recomputing means deserialising the whole polyline.  ``bbox`` also lets
    the deviation evaluator reject an obviously-far point without walking every
    segment.
    """

    __tablename__ = "planned_routes"
    __table_args__ = (
        UniqueConstraint("organization_id", "name", name="uq_planned_routes_org_name"),
        CheckConstraint("point_count >= 2", name="ck_planned_routes_min_points"),
        CheckConstraint(
            "total_length_meters > 0", name="ck_planned_routes_positive_length"
        ),
        CheckConstraint(
            "jsonb_typeof(geometry) = 'array'", name="ck_planned_routes_geometry_array"
        ),
        # Route picker: "routes for my organization, newest first".
        Index(
            "ix_planned_routes_organization_id_created_at",
            "organization_id",
            "created_at",
        ),
    )

    organization_id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    source_filename: Mapped[str | None] = mapped_column(String(512), nullable=True)
    source_format: Mapped[str] = mapped_column(String(16), nullable=False, server_default="kml")

    geometry: Mapped[list[Any]] = mapped_column(JSONB, nullable=False)
    point_count: Mapped[int] = mapped_column(Integer, nullable=False)
    total_length_meters: Mapped[float] = mapped_column(Float, nullable=False)
    bbox: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)

    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        # Keep the route if the uploader's account is removed — audit trail
        # should degrade to "unknown user", not delete fleet configuration.
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    organization: Mapped["Organization"] = relationship(back_populates="planned_routes")

    def to_geometry(self) -> RouteGeometry:
        """Rehydrate the domain value object.

        Callers that evaluate many telemetry points against one route should
        hold on to the result rather than calling this per point — see the
        route cache in ``services/deviation_service.py``.
        """
        return RouteGeometry.from_stored(self.geometry)

    def __repr__(self) -> str:  # pragma: no cover
        return f"<PlannedRoute {self.name} points={self.point_count}>"
