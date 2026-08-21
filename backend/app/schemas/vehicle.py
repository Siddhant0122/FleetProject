from __future__ import annotations

import re
import uuid
from datetime import datetime

from pydantic import Field, field_validator

from app.domain.vehicles.presence import PresenceState
from app.schemas.common import ApiModel

_DEVICE_CODE_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{1,63}$")


class VehicleCreateRequest(ApiModel):
    device_code: str = Field(
        min_length=2,
        max_length=64,
        description="Fleet identifier, unique within the organization (e.g. TRK-014).",
    )
    name: str = Field(min_length=1, max_length=255)
    make: str | None = Field(default=None, max_length=128)
    model: str | None = Field(default=None, max_length=128)
    license_plate: str | None = Field(default=None, max_length=32)
    #: Super admins must state the target fleet; org users may not (their own
    #: organization is taken from the token).  Enforced in the route, not here,
    #: because it depends on the caller's role.
    organization_id: uuid.UUID | None = None

    @field_validator("device_code")
    @classmethod
    def _validate_device_code(cls, value: str) -> str:
        normalised = value.strip().upper()
        if not _DEVICE_CODE_RE.match(normalised):
            raise ValueError(
                "device_code must be 2-64 characters of A-Z, 0-9, hyphen or underscore"
            )
        return normalised


class VehicleUpdateRequest(ApiModel):
    """``device_code`` is absent on purpose: it is the identifier printed on the
    asset and referenced by the installed device configuration.  Changing it
    through a PATCH would desynchronise the two.
    """

    name: str | None = Field(default=None, min_length=1, max_length=255)
    make: str | None = Field(default=None, max_length=128)
    model: str | None = Field(default=None, max_length=128)
    license_plate: str | None = Field(default=None, max_length=32)
    is_active: bool | None = None


class VehiclePositionResponse(ApiModel):
    latitude: float
    longitude: float
    recorded_at: datetime


class VehicleResponse(ApiModel):
    id: uuid.UUID
    organization_id: uuid.UUID
    device_code: str
    name: str
    make: str | None
    model: str | None
    license_plate: str | None
    is_active: bool
    created_at: datetime

    # --- derived presence, computed per response ------------------------- #
    #: Never stored.  See ``domain/vehicles/presence.py`` for why a persisted
    #: boolean cannot stay truthful.
    presence: PresenceState
    last_seen_at: datetime | None
    seconds_since_seen: float | None
    last_position: VehiclePositionResponse | None = None

    #: The vehicle's currently running trip, when the caller asked for it.
    active_trip_id: uuid.UUID | None = None

    #: The MQTT topic this vehicle's device should publish to.  Exposed so the
    #: simulator (and a real device provisioning flow) can be configured from
    #: the API instead of from a hardcoded convention on both sides.
    telemetry_topic: str | None = None


class FleetSnapshotResponse(ApiModel):
    """Initial payload for the live map.

    The dashboard loads this once over HTTP and then receives deltas over the
    WebSocket.  Without it the map would be blank until every vehicle happened
    to publish — up to a full heartbeat interval of an apparently broken UI.
    Snapshot-then-stream is the standard fix and it is why the frontend never
    polls.
    """

    vehicles: list[VehicleResponse]
    generated_at: datetime
    offline_threshold_seconds: int
