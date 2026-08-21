from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import Boolean, CheckConstraint, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:  # pragma: no cover - typing only
    from app.models.planned_route import PlannedRoute
    from app.models.user import User
    from app.models.vehicle import Vehicle


class Organization(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """A tenant.  The root of every ownership chain in the schema.

    ``slug`` is a human-usable stable handle (URLs, log lines, MQTT topic
    documentation).  It is unique and immutable in practice; renaming an
    organization changes ``name``, not ``slug``, so external references do not
    break.

    ``is_active`` is a soft disable.  Deleting a tenant is not the operation an
    operator wants when a customer churns — the telemetry history has to remain
    auditable — so deactivation blocks login and API access while preserving the
    rows.  Hard deletion, if ever needed, is a deliberate admin action that
    cascades (see the FK definitions on child tables).
    """

    __tablename__ = "organizations"
    __table_args__ = (
        CheckConstraint("length(trim(name)) > 0", name="ck_organizations_name_not_blank"),
        CheckConstraint("slug ~ '^[a-z0-9][a-z0-9-]{1,62}$'", name="ck_organizations_slug_format"),
    )

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    slug: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    contact_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")

    users: Mapped[list["User"]] = relationship(
        back_populates="organization", cascade="all, delete-orphan", passive_deletes=True
    )
    vehicles: Mapped[list["Vehicle"]] = relationship(
        back_populates="organization", cascade="all, delete-orphan", passive_deletes=True
    )
    planned_routes: Mapped[list["PlannedRoute"]] = relationship(
        back_populates="organization", cascade="all, delete-orphan", passive_deletes=True
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Organization {self.slug}>"
