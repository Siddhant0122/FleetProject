from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import EmailStr, Field, field_validator, model_validator

from app.domain.users.roles import Role
from app.schemas.common import ApiModel


class UserCreateRequest(ApiModel):
    """Invite-only onboarding payload.

    ``organization_id`` is *not* here.  The target organization comes from the
    URL (``POST /organizations/{organization_id}/users``), which the authorization
    dependency has already validated against the caller's scope.  Accepting it in
    the body as well would create two sources of truth and an obvious
    privilege-escalation shape ("path says org A, body says org B").

    ``role`` is restricted to org-scoped roles by the validator below: a super
    admin is provisioned by the seed/CLI path, never by an HTTP endpoint, so
    there is no request that can mint platform-wide access.
    """

    email: EmailStr
    full_name: str = Field(min_length=1, max_length=255)
    role: Role = Role.ORG_USER
    #: Optional. When omitted the API generates one and returns it exactly once.
    password: str | None = Field(default=None, min_length=12, max_length=72)
    receives_alerts: bool = True

    @field_validator("email")
    @classmethod
    def _normalise_email(cls, value: str) -> str:
        return value.strip().lower()

    @field_validator("role")
    @classmethod
    def _reject_super_admin(cls, value: Role) -> Role:
        if value is Role.SUPER_ADMIN:
            raise ValueError(
                "SUPER_ADMIN accounts cannot be created through this endpoint"
            )
        return value

    @model_validator(mode="after")
    def _check_password_strength(self) -> "UserCreateRequest":
        if self.password is None:
            return self
        if len(self.password.encode()) > 72:
            raise ValueError("password must be at most 72 bytes")
        classes = sum(
            (
                any(c.islower() for c in self.password),
                any(c.isupper() for c in self.password),
                any(c.isdigit() for c in self.password),
                any(not c.isalnum() for c in self.password),
            )
        )
        if classes < 3:
            raise ValueError(
                "password must include at least three of: lowercase, uppercase, "
                "digit, symbol"
            )
        return self


class UserUpdateRequest(ApiModel):
    full_name: str | None = Field(default=None, min_length=1, max_length=255)
    role: Role | None = None
    is_active: bool | None = None
    receives_alerts: bool | None = None

    @field_validator("role")
    @classmethod
    def _reject_super_admin(cls, value: Role | None) -> Role | None:
        if value is Role.SUPER_ADMIN:
            raise ValueError("cannot promote a user to SUPER_ADMIN via the API")
        return value


class UserResponse(ApiModel):
    id: uuid.UUID
    email: str
    full_name: str
    role: Role
    organization_id: uuid.UUID | None
    is_active: bool
    receives_alerts: bool
    last_login_at: datetime | None
    created_at: datetime


class UserCreatedResponse(UserResponse):
    """Returned once, on creation, when the server generated the password.

    Shown to the inviting admin so they can hand it over out-of-band.  It is
    never stored in plaintext and never retrievable again — a subsequent GET of
    this user returns ``UserResponse`` with no password field at all.
    """

    generated_password: str | None = Field(
        default=None,
        description=(
            "Present only when the server generated the password. "
            "Shown once; not recoverable afterwards."
        ),
    )
