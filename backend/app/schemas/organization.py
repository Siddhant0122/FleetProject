from __future__ import annotations

import re
import uuid
from datetime import datetime

from pydantic import EmailStr, Field, field_validator

from app.schemas.common import ApiModel

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}$")


class OrganizationCreateRequest(ApiModel):
    name: str = Field(min_length=2, max_length=255)
    slug: str = Field(
        min_length=2,
        max_length=64,
        description="Lowercase URL-safe handle; immutable once created.",
    )
    contact_email: EmailStr | None = None

    @field_validator("slug")
    @classmethod
    def _validate_slug(cls, value: str) -> str:
        normalised = value.strip().lower()
        if not _SLUG_RE.match(normalised):
            raise ValueError(
                "slug must be lowercase alphanumeric with hyphens, 2-64 chars, "
                "and start with a letter or digit"
            )
        return normalised


class OrganizationUpdateRequest(ApiModel):
    """Note the absence of ``slug``.

    The slug appears in logs and operational tooling; letting it change would
    silently break every external reference to the tenant.  Renaming is
    ``name``.
    """

    name: str | None = Field(default=None, min_length=2, max_length=255)
    contact_email: EmailStr | None = None
    is_active: bool | None = None


class OrganizationResponse(ApiModel):
    id: uuid.UUID
    name: str
    slug: str
    contact_email: str | None
    is_active: bool
    created_at: datetime
    updated_at: datetime


class OrganizationSummaryResponse(OrganizationResponse):
    """Organization plus counts, for the super-admin overview.

    The counts come from an aggregate query the service runs once for the whole
    page, not per row — a per-row count is the classic N+1 that turns a fast
    list into a timeout at a few hundred tenants.
    """

    user_count: int = 0
    vehicle_count: int = 0
    active_trip_count: int = 0
