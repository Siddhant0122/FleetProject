"""The telemetry reading value object and its validation rules.

This is the trust boundary for MQTT input.  ``broker.emqx.io`` is a public
broker: anyone can publish to our topic prefix.  Therefore a message is treated
exactly like an anonymous HTTP body — parsed, range-checked, and stripped of
anything it should not be able to influence.

What the payload may **not** decide:

* ``organization_id`` — resolved from the vehicle row in PostgreSQL.  A payload
  claiming another tenant's org id is ignored, so a hostile publisher cannot
  write into a fleet it does not own.
* ``trip_id`` — resolved from the vehicle's currently RUNNING trip.
* ``vehicle_id`` — taken from the *topic*, then looked up; the payload copy must
  match or the message is rejected (catches misrouted/replayed publishes).

Physical range checks are cheap and catch both corrupt sensors and malicious
input before either reaches the database.  A value outside a physically possible
range is a permanent failure: it is dropped and counted, never retried.
"""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from app.core.exceptions import TelemetryValidationError
from app.domain.routes.geometry import Coordinate

# Physically plausible envelopes for the sensors this platform ingests.
TEMPERATURE_RANGE_C = (-90.0, 70.0)  # coldest/hottest surface temps on record
HUMIDITY_RANGE_PCT = (0.0, 100.0)
DEW_POINT_RANGE_C = (-90.0, 60.0)
ELEVATION_RANGE_M = (-500.0, 9000.0)  # Dead Sea shore .. above Everest


@dataclass(frozen=True, slots=True)
class TelemetryReading:
    """A validated sensor sample, ready to persist and to publish.

    Immutable on purpose: the same instance flows to PostgreSQL, to Redis and
    into the deviation evaluator, and none of them may mutate it for the others.
    """

    message_id: uuid.UUID
    vehicle_id: uuid.UUID
    latitude: float
    longitude: float
    temperature_c: float
    humidity_pct: float
    dew_point_c: float
    elevation_m: float
    recorded_at: datetime

    @property
    def coordinate(self) -> Coordinate:
        """``(lon, lat)`` for the geometry helpers."""
        return (self.longitude, self.latitude)

    def to_wire(self) -> dict[str, Any]:
        """Redis / WebSocket representation.

        Tenant and trip identifiers are *not* here: they are added by the
        processor after it has authoritatively resolved them, so this object can
        never carry a claim the payload made about them.
        """
        return {
            "message_id": str(self.message_id),
            "vehicle_id": str(self.vehicle_id),
            "latitude": self.latitude,
            "longitude": self.longitude,
            "temperature_c": self.temperature_c,
            "humidity_pct": self.humidity_pct,
            "dew_point_c": self.dew_point_c,
            "elevation_m": self.elevation_m,
            "recorded_at": self.recorded_at.isoformat(),
        }


def _require_number(payload: Mapping[str, Any], key: str, aliases: tuple[str, ...] = ()) -> float:
    for candidate in (key, *aliases):
        if candidate in payload and payload[candidate] is not None:
            try:
                value = float(payload[candidate])
            except (TypeError, ValueError) as exc:
                raise TelemetryValidationError(
                    f"field {candidate!r} is not a number"
                ) from exc
            if math.isnan(value) or math.isinf(value):
                raise TelemetryValidationError(f"field {candidate!r} is not finite")
            return value
    raise TelemetryValidationError(f"missing required field {key!r}")


def _check_range(name: str, value: float, bounds: tuple[float, float]) -> float:
    low, high = bounds
    if not (low <= value <= high):
        raise TelemetryValidationError(
            f"{name} {value} outside plausible range [{low}, {high}]"
        )
    return value


def parse_timestamp(raw: Any) -> datetime:
    """Accept ISO-8601 (with or without ``Z``) or a numeric epoch."""
    if isinstance(raw, (int, float)):
        try:
            return datetime.fromtimestamp(float(raw), tz=timezone.utc)
        except (OverflowError, OSError, ValueError) as exc:
            raise TelemetryValidationError("timestamp out of range") from exc
    if not isinstance(raw, str):
        raise TelemetryValidationError("timestamp must be an ISO-8601 string or epoch")
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise TelemetryValidationError(f"unparseable timestamp {raw!r}") from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def build_reading(
    payload: Mapping[str, Any],
    *,
    topic_vehicle_id: uuid.UUID,
    max_clock_skew_seconds: int,
    max_age_seconds: int,
    now: datetime | None = None,
) -> TelemetryReading:
    """Validate an untrusted MQTT payload into a ``TelemetryReading``.

    Raises ``TelemetryValidationError`` (permanent, drop-and-count) on anything
    malformed, out of range, or inconsistent with the topic it arrived on.
    """
    if not isinstance(payload, Mapping):
        raise TelemetryValidationError("payload must be a JSON object")

    # --- identity ---------------------------------------------------------
    raw_vehicle = payload.get("vehicle_id")
    if raw_vehicle is not None:
        try:
            claimed = uuid.UUID(str(raw_vehicle))
        except ValueError as exc:
            raise TelemetryValidationError("vehicle_id is not a valid UUID") from exc
        if claimed != topic_vehicle_id:
            # Mismatch means the message was published to the wrong topic or
            # replayed; either way we refuse to guess which id is right.
            raise TelemetryValidationError(
                "payload vehicle_id does not match the topic vehicle_id"
            )

    # message_id makes telemetry processing idempotent.  A device that does not
    # supply one gets a synthetic id, which means at-least-once delivery of that
    # message can duplicate; the DB unique index on (trip_id, message_id) then
    # cannot help, so we log this case as a device-quality problem.
    raw_message_id = payload.get("message_id") or payload.get("id")
    if raw_message_id:
        try:
            message_id = uuid.UUID(str(raw_message_id))
        except ValueError as exc:
            raise TelemetryValidationError("message_id is not a valid UUID") from exc
    else:
        message_id = uuid.uuid4()

    # --- time -------------------------------------------------------------
    if "timestamp" not in payload and "recorded_at" not in payload:
        raise TelemetryValidationError("missing required field 'timestamp'")
    recorded_at = parse_timestamp(payload.get("timestamp") or payload.get("recorded_at"))
    now = now or datetime.now(timezone.utc)
    if recorded_at - now > timedelta(seconds=max_clock_skew_seconds):
        raise TelemetryValidationError(
            "timestamp is too far in the future (device clock skew)"
        )
    if now - recorded_at > timedelta(seconds=max_age_seconds):
        # Stale replay: accepting it would corrupt the live map's notion of
        # "current position" and could resurrect a finished trip's path.
        raise TelemetryValidationError("timestamp is older than the accepted window")

    # --- sensors ----------------------------------------------------------
    latitude = _check_range("latitude", _require_number(payload, "latitude", ("lat",)), (-90.0, 90.0))
    longitude = _check_range(
        "longitude", _require_number(payload, "longitude", ("lon", "lng")), (-180.0, 180.0)
    )
    temperature = _check_range(
        "temperature", _require_number(payload, "temperature", ("temperature_c", "temp")),
        TEMPERATURE_RANGE_C,
    )
    humidity = _check_range(
        "humidity", _require_number(payload, "humidity", ("humidity_pct",)),
        HUMIDITY_RANGE_PCT,
    )
    dew_point = _check_range(
        "dew_point", _require_number(payload, "dew_point", ("dew_point_c", "dewpoint")),
        DEW_POINT_RANGE_C,
    )
    elevation = _check_range(
        "elevation", _require_number(payload, "elevation", ("elevation_m", "altitude")),
        ELEVATION_RANGE_M,
    )

    # Cross-field physics: dew point cannot exceed air temperature.  A device
    # reporting otherwise is faulty or spoofed.  Allow 0.5 °C for independent
    # sensor rounding.
    if dew_point > temperature + 0.5:
        raise TelemetryValidationError(
            f"dew_point {dew_point} exceeds temperature {temperature}"
        )

    return TelemetryReading(
        message_id=message_id,
        vehicle_id=topic_vehicle_id,
        latitude=latitude,
        longitude=longitude,
        temperature_c=temperature,
        humidity_pct=humidity,
        dew_point_c=dew_point,
        elevation_m=elevation,
        recorded_at=recorded_at,
    )
