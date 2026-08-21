from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import EmailStr, Field, field_validator

from app.domain.users.roles import Permission, Role
from app.schemas.common import ApiModel


class LoginRequest(ApiModel):
    # Deliberately NOT EmailStr.
    #
    # EmailStr applies *deliverability* validation, which rejects RFC 6761
    # special-use domains such as .local, .test and .invalid. Login is a
    # **lookup against data this system already provisioned**, so rejecting an
    # address the system itself created is a bug, not a safety feature — it made
    # the seeded super admin (admin@fleet.local) unable to authenticate at all,
    # returning a confusing 422 instead of even reaching credential checking.
    #
    # Deliverability validation belongs at *creation* time, where refusing an
    # undeliverable address is genuinely useful; UserCreateRequest keeps
    # EmailStr for exactly that reason. Here we only normalise and check shape.
    email: str = Field(min_length=3, max_length=320)
    # min_length is a real control (it rejects empty submissions before they
    # cost a bcrypt verify); there is deliberately no *complexity* rule on
    # login, because rejecting a login for a weak password tells an attacker
    # the password shape.  Complexity is enforced at creation time only.
    password: str = Field(min_length=1, max_length=72)

    @field_validator("email")
    @classmethod
    def _normalise(cls, value: str) -> str:
        normalised = value.strip().lower()
        # Minimal shape check only. Anything more would reintroduce the
        # possibility of rejecting a stored account.
        if "@" not in normalised[1:-1]:
            raise ValueError("email must contain @")
        return normalised


class TokenResponse(ApiModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int = Field(description="Seconds until the access token expires.")
    user: "CurrentUserResponse"


class CurrentUserResponse(ApiModel):
    """``GET /auth/me`` — what the frontend uses to decide what to render.

    ``permissions`` is sent so the UI can hide controls the caller cannot use.
    This is a *usability* feature and is stated as such: the backend re-checks
    every permission on every request, so a client that ignores this list gains
    nothing.  Shipping it is what lets the frontend avoid hardcoding a second,
    drifting copy of the role table.
    """

    id: uuid.UUID
    email: str
    full_name: str
    role: Role
    organization_id: uuid.UUID | None
    organization_name: str | None = None
    permissions: list[Permission] = Field(default_factory=list)
    receives_alerts: bool = True
    last_login_at: datetime | None = None


class PasswordChangeRequest(ApiModel):
    current_password: str = Field(min_length=1, max_length=72)
    new_password: str = Field(min_length=12, max_length=72)

    @field_validator("new_password")
    @classmethod
    def _strength(cls, value: str) -> str:
        """Length-first policy.

        12 characters minimum with a light character-class requirement.  Long
        beats baroque: composition rules push users toward `Password1!`, whereas
        length is what actually costs an offline attacker.  bcrypt's 72-byte
        limit is the upper bound and is enforced rather than truncated.
        """
        if len(value.encode()) > 72:
            raise ValueError("password must be at most 72 bytes")
        classes = sum(
            bool(fn(value))
            for fn in (
                lambda v: any(c.islower() for c in v),
                lambda v: any(c.isupper() for c in v),
                lambda v: any(c.isdigit() for c in v),
                lambda v: any(not c.isalnum() for c in v),
            )
        )
        if classes < 3:
            raise ValueError(
                "password must include at least three of: lowercase, uppercase, "
                "digit, symbol"
            )
        return value


TokenResponse.model_rebuild()
