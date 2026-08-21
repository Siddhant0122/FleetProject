from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.domain.users.roles import Role
from app.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin

if TYPE_CHECKING:  # pragma: no cover
    from app.models.organization import Organization


class User(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """An account.  ``organization_id IS NULL`` exactly for SUPER_ADMIN.

    The nullable-FK-plus-CHECK design keeps one table for all accounts while
    making the "super admins have no tenant" rule a *database* invariant rather
    than a convention.  ``ck_users_role_org_consistency`` makes it impossible to
    store an org-scoped super admin (which would silently narrow platform
    access) or a tenant user with no tenant (which would make every tenant
    filter match nothing — or, worse, everything, if some query were written as
    ``organization_id IS NULL OR organization_id = :org``).

    Email uniqueness is case-insensitive, via a unique index on
    ``lower(email)``.  A plain ``UNIQUE(email)`` would let ``Bob@x.com`` and
    ``bob@x.com`` coexist, which is an account-confusion vector at login.
    Emails are also normalised to lower-case on write so the stored value and
    the index agree.  That same index serves the login lookup, so login is one
    index probe, not a scan.
    """

    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint(
            "(role = 'SUPER_ADMIN' AND organization_id IS NULL) OR "
            "(role <> 'SUPER_ADMIN' AND organization_id IS NOT NULL)",
            name="ck_users_role_org_consistency",
        ),
        CheckConstraint(
            "role IN ('SUPER_ADMIN', 'ORG_ADMIN', 'ORG_USER')",
            name="ck_users_role_valid",
        ),
        CheckConstraint("position('@' in email) > 1", name="ck_users_email_shape"),
        # Functional unique index — expressed with text() because the target is
        # an expression, not a column.
        Index("uq_users_email_lower", text("lower(email)"), unique=True),
        # Tenant user listing: "all users in org X, active first".
        Index("ix_users_organization_id_email", "organization_id", "email"),
    )

    organization_id: Mapped[uuid.UUID | None] = mapped_column(
        PgUUID(as_uuid=True),
        # A tenant's users are meaningless without the tenant, so a hard tenant
        # delete removes them.  Ordinary churn uses is_active instead and never
        # reaches this path.
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=True,
    )
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    full_name: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    last_login_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: Whether this user receives route-deviation emails for its fleet.
    receives_alerts: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="true"
    )

    organization: Mapped["Organization | None"] = relationship(back_populates="users")

    @property
    def role_enum(self) -> Role:
        return Role(self.role)

    @property
    def is_super_admin(self) -> bool:
        return self.role == Role.SUPER_ADMIN.value

    def __repr__(self) -> str:  # pragma: no cover
        return f"<User {self.email} role={self.role}>"
