"""Telemetry payload validation — the MQTT trust boundary.

``broker.emqx.io`` is a public broker: anyone can publish to our topic prefix.
So a telemetry payload is treated exactly like an anonymous HTTP body, and these
tests assert that the things a payload must *not* be able to influence are in
fact ignored.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from app.core.exceptions import TelemetryValidationError
from app.domain.telemetry.reading import build_reading, parse_timestamp

VEHICLE_ID = uuid.UUID("dddddddd-dddd-4ddd-8ddd-dddddddddddd")
NOW = datetime(2026, 3, 1, 12, 0, 0, tzinfo=timezone.utc)


def payload(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "message_id": str(uuid.uuid4()),
        "vehicle_id": str(VEHICLE_ID),
        "latitude": 12.9716,
        "longitude": 77.5946,
        "temperature": 28.5,
        "humidity": 62.0,
        "dew_point": 20.4,
        "elevation": 920.0,
        "timestamp": NOW.isoformat(),
    }
    base.update(overrides)
    return base


def build(**overrides: Any):
    return build_reading(
        payload(**overrides),
        topic_vehicle_id=VEHICLE_ID,
        max_clock_skew_seconds=300,
        max_age_seconds=3600,
        now=NOW,
    )


class TestHappyPath:
    def test_valid_payload_parses(self) -> None:
        reading = build()
        assert reading.vehicle_id == VEHICLE_ID
        assert reading.latitude == 12.9716
        assert reading.temperature_c == 28.5
        assert reading.recorded_at == NOW

    def test_coordinate_property_is_lon_lat(self) -> None:
        """The geometry helpers take ``(lon, lat)``; getting this backwards is
        the single most common bug in geospatial code, so it is asserted.
        """
        reading = build()
        assert reading.coordinate == (77.5946, 12.9716)

    def test_accepts_common_field_aliases(self) -> None:
        """Real devices are inconsistent (``lat``/``lon``, ``temp``,
        ``altitude``).  Accepting the obvious aliases avoids a per-vendor shim.
        """
        reading = build_reading(
            {
                "message_id": str(uuid.uuid4()),
                "lat": 1.0,
                "lng": 2.0,
                "temp": 20.0,
                "humidity_pct": 50.0,
                "dewpoint": 9.3,
                "altitude": 100.0,
                "recorded_at": NOW.isoformat(),
            },
            topic_vehicle_id=VEHICLE_ID,
            max_clock_skew_seconds=300,
            max_age_seconds=3600,
            now=NOW,
        )
        assert reading.latitude == 1.0
        assert reading.longitude == 2.0
        assert reading.temperature_c == 20.0

    def test_wire_payload_omits_tenant_and_trip(self) -> None:
        """``to_wire`` must not carry ``organization_id`` or ``trip_id``.

        Those are resolved server-side from the vehicle row and the active trip.
        If the value object could carry them, a payload's claim about them could
        reach Redis and then a dashboard.
        """
        wire = build().to_wire()
        assert "organization_id" not in wire
        assert "trip_id" not in wire


class TestIdentitySpoofing:
    def test_payload_vehicle_id_must_match_the_topic(self) -> None:
        """A mismatch means the message was misrouted or replayed.  We refuse to
        guess which id is authoritative rather than silently trusting one.
        """
        other = uuid.uuid4()
        with pytest.raises(TelemetryValidationError, match="does not match"):
            build(vehicle_id=str(other))

    def test_missing_payload_vehicle_id_is_fine(self) -> None:
        """The topic is the authority, so the payload copy is optional."""
        data = payload()
        del data["vehicle_id"]
        reading = build_reading(
            data,
            topic_vehicle_id=VEHICLE_ID,
            max_clock_skew_seconds=300,
            max_age_seconds=3600,
            now=NOW,
        )
        assert reading.vehicle_id == VEHICLE_ID

    def test_malformed_vehicle_id_is_rejected(self) -> None:
        with pytest.raises(TelemetryValidationError, match="valid UUID"):
            build(vehicle_id="'; DROP TABLE vehicles; --")

    def test_organization_id_in_the_payload_is_ignored(self) -> None:
        """The important one.  A hostile publisher naming another tenant must
        not be able to write into that tenant's fleet — the field is simply not
        read, and the reading carries no organization at all.
        """
        reading = build(organization_id=str(uuid.uuid4()))
        assert not hasattr(reading, "organization_id")
        assert "organization_id" not in reading.to_wire()

    def test_trip_id_in_the_payload_is_ignored(self) -> None:
        reading = build(trip_id=str(uuid.uuid4()))
        assert not hasattr(reading, "trip_id")


class TestMessageId:
    def test_supplied_message_id_is_preserved(self) -> None:
        """It is the idempotency key for the ``(trip_id, message_id)`` unique
        index, so it must survive validation unchanged.
        """
        message_id = uuid.uuid4()
        assert build(message_id=str(message_id)).message_id == message_id

    def test_missing_message_id_gets_a_synthetic_one(self) -> None:
        data = payload()
        del data["message_id"]
        reading = build_reading(
            data,
            topic_vehicle_id=VEHICLE_ID,
            max_clock_skew_seconds=300,
            max_age_seconds=3600,
            now=NOW,
        )
        assert isinstance(reading.message_id, uuid.UUID)

    def test_malformed_message_id_is_rejected(self) -> None:
        with pytest.raises(TelemetryValidationError, match="message_id"):
            build(message_id="abc")


class TestRangeValidation:
    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("latitude", 91.0),
            ("latitude", -91.0),
            ("longitude", 181.0),
            ("longitude", -181.0),
            ("humidity", 101.0),
            ("humidity", -1.0),
            ("temperature", 200.0),
            ("temperature", -200.0),
            ("elevation", 100000.0),
            ("elevation", -10000.0),
        ],
    )
    def test_out_of_range_values_are_rejected(self, field: str, value: float) -> None:
        with pytest.raises(TelemetryValidationError):
            build(**{field: value})

    def test_dew_point_above_temperature_is_rejected(self) -> None:
        """Physically impossible — a faulty or spoofed sensor.  The database has
        no CHECK for this cross-field relation, so this is the only place it is
        caught.
        """
        with pytest.raises(TelemetryValidationError, match="dew_point"):
            build(temperature=10.0, dew_point=25.0)

    def test_dew_point_marginally_above_is_tolerated(self) -> None:
        """0.5 °C of slack: two independent sensors rounding differently should
        not drop an otherwise-good reading.
        """
        assert build(temperature=20.0, dew_point=20.3) is not None

    @pytest.mark.parametrize("field", ["latitude", "longitude", "temperature", "humidity", "dew_point", "elevation"])
    def test_missing_required_fields_are_rejected(self, field: str) -> None:
        data = payload()
        del data[field]
        with pytest.raises(TelemetryValidationError, match="missing required field"):
            build_reading(
                data,
                topic_vehicle_id=VEHICLE_ID,
                max_clock_skew_seconds=300,
                max_age_seconds=3600,
                now=NOW,
            )

    @pytest.mark.parametrize("value", ["not-a-number", None, [], {}])
    def test_non_numeric_sensor_values_are_rejected(self, value: Any) -> None:
        with pytest.raises(TelemetryValidationError):
            build(temperature=value)

    @pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
    def test_non_finite_values_are_rejected(self, value: float) -> None:
        """NaN would poison every downstream aggregate — a NaN distance makes the
        trip's odometer NaN permanently, and no later reading can repair it.
        """
        with pytest.raises(TelemetryValidationError, match="finite"):
            build(latitude=value)


class TestTimestamps:
    def test_iso_with_z_suffix(self) -> None:
        assert parse_timestamp("2026-03-01T12:00:00Z") == NOW

    def test_iso_with_offset(self) -> None:
        assert parse_timestamp("2026-03-01T17:30:00+05:30") == NOW

    def test_naive_iso_is_assumed_utc(self) -> None:
        assert parse_timestamp("2026-03-01T12:00:00") == NOW

    def test_numeric_epoch(self) -> None:
        assert parse_timestamp(NOW.timestamp()) == NOW

    def test_unparseable_timestamp_is_rejected(self) -> None:
        with pytest.raises(TelemetryValidationError):
            parse_timestamp("last tuesday")

    def test_missing_timestamp_is_rejected(self) -> None:
        data = payload()
        del data["timestamp"]
        with pytest.raises(TelemetryValidationError, match="timestamp"):
            build_reading(
                data,
                topic_vehicle_id=VEHICLE_ID,
                max_clock_skew_seconds=300,
                max_age_seconds=3600,
                now=NOW,
            )

    def test_far_future_timestamp_is_rejected(self) -> None:
        """Device clock skew.  Accepting it would let one bad device park itself
        permanently at the top of every "latest reading" query.
        """
        future = (NOW + timedelta(hours=2)).isoformat()
        with pytest.raises(TelemetryValidationError, match="future"):
            build(timestamp=future)

    def test_small_clock_skew_is_tolerated(self) -> None:
        """Within the configured window: real devices are seconds off, and
        rejecting them would drop good data.
        """
        assert build(timestamp=(NOW + timedelta(seconds=120)).isoformat()) is not None

    def test_stale_timestamp_is_rejected(self) -> None:
        """A replayed old reading would corrupt the live map's notion of "now"
        and could append to a trail that has already ended.
        """
        stale = (NOW - timedelta(hours=5)).isoformat()
        with pytest.raises(TelemetryValidationError, match="older than"):
            build(timestamp=stale)


class TestPayloadShape:
    @pytest.mark.parametrize("bad", ["a string", 42, None, [1, 2, 3]])
    def test_non_object_payloads_are_rejected(self, bad: Any) -> None:
        with pytest.raises(TelemetryValidationError):
            build_reading(
                bad,
                topic_vehicle_id=VEHICLE_ID,
                max_clock_skew_seconds=300,
                max_age_seconds=3600,
                now=NOW,
            )

    def test_reading_is_immutable(self) -> None:
        """The same instance flows to PostgreSQL, to Redis and into the deviation
        evaluator; none of them may mutate it for the others.
        """
        reading = build()
        with pytest.raises((AttributeError, TypeError)):
            reading.latitude = 0.0  # type: ignore[misc]
