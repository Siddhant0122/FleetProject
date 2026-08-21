"""The ingestion pipeline against real PostgreSQL and Redis.

Driven through ``TelemetryService.ingest`` — the exact function the MQTT worker
calls — rather than a test-only shortcut. Testing a parallel implementation would
prove nothing about the real one.

What genuinely needs a real database here:

* the trip gate depends on ``telemetry_readings.trip_id`` being NOT NULL and on
  the partial index that finds the RUNNING trip;
* idempotency depends on ``ON CONFLICT (trip_id, message_id) DO NOTHING``, whose
  entire point is that the database resolves the race;
* the deviation state machine reads its state from an open ``route_deviations``
  row guarded by a partial unique index;
* the roll-up counters use ``SET x = x + :delta`` so concurrent processors cannot
  lose an update.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import func, select

from app.domain.organizations.tenant import TenantScope
from app.domain.users.principal import Principal
from app.domain.users.roles import Role
from app.models.alert import Alert
from app.models.route_deviation import RouteDeviation
from app.models.telemetry import TelemetryReadingRow
from app.models.trip import Trip
from app.repositories.alert_repository import AlertRepository
from app.repositories.deviation_repository import DeviationRepository
from app.repositories.route_repository import RouteRepository
from app.repositories.telemetry_repository import TelemetryRepository
from app.repositories.trip_repository import TripRepository
from app.repositories.user_repository import UserRepository
from app.repositories.vehicle_repository import VehicleRepository
from app.services.alert_service import AlertService
from app.services.deviation_service import DeviationService, RouteGeometryCache
from app.services.telemetry_service import IngestionStatus, TelemetryService
from app.services.trip_service import TripService
from tests.conftest import requires_postgres, requires_redis
from tests.db_fixtures import DEMO_ROUTE_POINTS

pytestmark = [requires_postgres, requires_redis, pytest.mark.integration]


@pytest.fixture
async def redis_client(integration_settings):  # noqa: ANN001, ANN201
    import redis.asyncio as redis_asyncio

    client = redis_asyncio.Redis.from_url(
        str(integration_settings.REDIS_URL), decode_responses=True
    )
    # Deviation cooldown keys must not leak between tests, or the second test to
    # trigger a deviation would find its email suppressed for reasons unrelated
    # to what it is asserting.
    await client.flushdb()
    yield client
    await client.flushdb()
    await client.aclose()


def build_pipeline(session, redis_client, settings, geometry_cache=None):  # noqa: ANN001, ANN201
    deviation_service = DeviationService(
        DeviationRepository(session),
        RouteRepository(session),
        settings,
        geometry_cache or RouteGeometryCache(),
    )
    alert_service = AlertService(
        AlertRepository(session), UserRepository(session), redis_client, settings
    )
    return TelemetryService(
        VehicleRepository(session),
        TripRepository(session),
        TelemetryRepository(session),
        deviation_service,
        alert_service,
        settings,
    )


def payload(latitude: float, longitude: float, **overrides):  # noqa: ANN201
    base = {
        "message_id": str(uuid.uuid4()),
        "latitude": latitude,
        "longitude": longitude,
        "temperature": 26.0,
        "humidity": 60.0,
        "dew_point": 17.8,
        "elevation": 900.0,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    base.update(overrides)
    return base


def principal_for(tenant):  # noqa: ANN001, ANN201
    return Principal(
        user_id=tenant.user.id,
        role=Role.ORG_USER,
        organization_id=tenant.id,
        email=tenant.user.email,
    )


def trip_service_for(session):  # noqa: ANN001, ANN201
    return TripService(
        TripRepository(session),
        VehicleRepository(session),
        RouteRepository(session),
        DeviationRepository(session),
    )


async def start_trip(session, tenant, *, with_route: bool):  # noqa: ANN001, ANN201
    trip = await trip_service_for(session).start_trip(
        principal=principal_for(tenant),
        scope=TenantScope.for_organization(tenant.id),
        vehicle_id=tenant.vehicle.id,
        planned_route_id=tenant.route.id if with_route else None,
        notes=None,
    )
    await session.commit()
    return trip


async def count_readings(session) -> int:  # noqa: ANN001
    return int(
        (
            await session.execute(select(func.count()).select_from(TelemetryReadingRow))
        ).scalar_one()
    )


class TestTripGate:
    """Nothing written before trip start, nothing recorded after trip stop."""

    async def test_telemetry_before_a_trip_is_not_persisted(
        self, db_session, redis_client, integration_settings, tenant_a
    ) -> None:
        service = build_pipeline(db_session, redis_client, integration_settings)
        longitude, latitude = DEMO_ROUTE_POINTS[0]

        result = await service.ingest(
            topic_vehicle_id=tenant_a.vehicle.id, payload=payload(latitude, longitude)
        )
        await db_session.commit()

        assert result.status is IngestionStatus.NO_ACTIVE_TRIP
        assert await count_readings(db_session) == 0

    async def test_presence_is_still_updated_between_trips(
        self, db_session, redis_client, integration_settings, tenant_a
    ) -> None:
        """A device that is reporting is online whether or not it is on a trip.

        Conflating "reachable" with "on a trip" would show an idle but healthy
        fleet as offline.
        """
        service = build_pipeline(db_session, redis_client, integration_settings)
        longitude, latitude = DEMO_ROUTE_POINTS[0]

        await service.ingest(
            topic_vehicle_id=tenant_a.vehicle.id, payload=payload(latitude, longitude)
        )
        await db_session.commit()
        await db_session.refresh(tenant_a.vehicle)

        assert tenant_a.vehicle.last_seen_at is not None
        assert tenant_a.vehicle.last_latitude == pytest.approx(latitude)

    async def test_telemetry_during_a_trip_is_persisted(
        self, db_session, redis_client, integration_settings, tenant_a
    ) -> None:
        trip = await start_trip(db_session, tenant_a, with_route=False)
        service = build_pipeline(db_session, redis_client, integration_settings)
        longitude, latitude = DEMO_ROUTE_POINTS[0]

        result = await service.ingest(
            topic_vehicle_id=tenant_a.vehicle.id, payload=payload(latitude, longitude)
        )
        await db_session.commit()

        assert result.status is IngestionStatus.STORED
        assert result.trip_id == trip.id
        # The tenant is derived from the vehicle row, never from the payload.
        assert result.organization_id == tenant_a.id
        assert await count_readings(db_session) == 1

    async def test_telemetry_after_the_trip_stops_is_rejected(
        self, db_session, redis_client, integration_settings, tenant_a
    ) -> None:
        await start_trip(db_session, tenant_a, with_route=False)
        await trip_service_for(db_session).stop_trip(
            principal=principal_for(tenant_a),
            scope=TenantScope.for_organization(tenant_a.id),
            vehicle_id=tenant_a.vehicle.id,
        )
        await db_session.commit()

        service = build_pipeline(db_session, redis_client, integration_settings)
        longitude, latitude = DEMO_ROUTE_POINTS[1]
        result = await service.ingest(
            topic_vehicle_id=tenant_a.vehicle.id, payload=payload(latitude, longitude)
        )
        await db_session.commit()

        assert result.status is IngestionStatus.NO_ACTIVE_TRIP
        assert await count_readings(db_session) == 0

    async def test_unknown_vehicle_is_rejected(
        self, db_session, redis_client, integration_settings
    ) -> None:
        """A hostile publisher on the shared public broker naming an id that does
        not exist.
        """
        service = build_pipeline(db_session, redis_client, integration_settings)
        result = await service.ingest(
            topic_vehicle_id=uuid.uuid4(), payload=payload(12.9, 77.6)
        )
        assert result.status is IngestionStatus.UNKNOWN_VEHICLE

    async def test_malformed_payload_is_rejected_without_a_write(
        self, db_session, redis_client, integration_settings, tenant_a
    ) -> None:
        await start_trip(db_session, tenant_a, with_route=False)
        service = build_pipeline(db_session, redis_client, integration_settings)

        result = await service.ingest(
            topic_vehicle_id=tenant_a.vehicle.id,
            payload={"latitude": 999.0, "longitude": 0.0, "timestamp": "now"},
        )
        await db_session.commit()

        assert result.status is IngestionStatus.INVALID
        assert await count_readings(db_session) == 0


class TestIdempotency:
    """MQTT QoS 1 is at-least-once, so redelivery is the normal case."""

    async def test_a_redelivered_message_is_stored_once(
        self, db_session, redis_client, integration_settings, tenant_a
    ) -> None:
        trip = await start_trip(db_session, tenant_a, with_route=False)
        service = build_pipeline(db_session, redis_client, integration_settings)
        longitude, latitude = DEMO_ROUTE_POINTS[0]
        message = payload(latitude, longitude)

        first = await service.ingest(
            topic_vehicle_id=tenant_a.vehicle.id, payload=message
        )
        await db_session.commit()
        second = await service.ingest(
            topic_vehicle_id=tenant_a.vehicle.id, payload=dict(message)
        )
        await db_session.commit()

        assert first.status is IngestionStatus.STORED
        assert second.status is IngestionStatus.DUPLICATE
        assert await count_readings(db_session) == 1

    async def test_a_duplicate_does_not_double_count_the_rollups(
        self, db_session, redis_client, integration_settings, tenant_a
    ) -> None:
        """The reason ``insert_idempotent`` returns a boolean.

        Re-running the roll-ups on a redelivery would inflate telemetry_count and
        distance_meters permanently — there is no reconciliation job, and adding
        one would be a worse design than making the insert authoritative.
        """
        trip = await start_trip(db_session, tenant_a, with_route=False)
        service = build_pipeline(db_session, redis_client, integration_settings)
        longitude, latitude = DEMO_ROUTE_POINTS[0]
        message = payload(latitude, longitude)

        for _ in range(4):
            await service.ingest(
                topic_vehicle_id=tenant_a.vehicle.id, payload=dict(message)
            )
            await db_session.commit()

        stored = (
            await db_session.execute(select(Trip).where(Trip.id == trip.id))
        ).scalar_one()
        assert stored.telemetry_count == 1

    async def test_distinct_message_ids_are_all_stored(
        self, db_session, redis_client, integration_settings, tenant_a
    ) -> None:
        trip = await start_trip(db_session, tenant_a, with_route=False)
        service = build_pipeline(db_session, redis_client, integration_settings)

        for longitude, latitude in DEMO_ROUTE_POINTS:
            await service.ingest(
                topic_vehicle_id=tenant_a.vehicle.id,
                payload=payload(latitude, longitude),
            )
            await db_session.commit()

        assert await count_readings(db_session) == len(DEMO_ROUTE_POINTS)
        stored = (
            await db_session.execute(select(Trip).where(Trip.id == trip.id))
        ).scalar_one()
        assert stored.telemetry_count == len(DEMO_ROUTE_POINTS)
        # Distance accumulated along the route rather than staying at zero.
        assert stored.distance_meters > 0


class TestRollups:
    async def test_distance_actually_accumulates(
        self, db_session, redis_client, integration_settings, tenant_a
    ) -> None:
        """Regression: the odometer was permanently stuck at 0.

        ``_distance_delta`` used to run *after* the insert, so
        ``get_last_for_trip`` (newest by recorded_at) returned the reading just
        written. Elapsed time was therefore always zero and the plausibility
        guard returned 0.0 every time.

        Nothing caught it: the other tests assert counts and route distance, and
        a "distance > 0" assertion did not exist. It was only visible by looking
        at real data in a deployment. This test is that assertion.
        """
        trip = await start_trip(db_session, tenant_a, with_route=False)
        service = build_pipeline(db_session, redis_client, integration_settings)
        base = datetime.now(timezone.utc)

        for index, (longitude, latitude) in enumerate(DEMO_ROUTE_POINTS):
            await service.ingest(
                topic_vehicle_id=tenant_a.vehicle.id,
                payload=payload(
                    latitude, longitude, timestamp=_iso_offset(base, index * 60)
                ),
            )
            await db_session.commit()

        stored = (
            await db_session.execute(select(Trip).where(Trip.id == trip.id))
        ).scalar_one()
        assert stored.telemetry_count == len(DEMO_ROUTE_POINTS)
        assert stored.distance_meters > 0, (
            "trip odometer did not accumulate; the distance delta is probably "
            "being computed after the insert again"
        )


    async def test_distance_accumulates_between_consecutive_readings(
        self, db_session, redis_client, integration_settings, tenant_a
    ) -> None:
        trip = await start_trip(db_session, tenant_a, with_route=False)
        service = build_pipeline(db_session, redis_client, integration_settings)
        base = datetime.now(timezone.utc)

        for index, (longitude, latitude) in enumerate(DEMO_ROUTE_POINTS):
            # One minute between samples, so the implied speed stays plausible
            # and the distance delta is actually accumulated.
            await service.ingest(
                topic_vehicle_id=tenant_a.vehicle.id,
                payload=payload(
                    latitude, longitude, timestamp=_iso_offset(base, index * 60)
                ),
            )
            await db_session.commit()

        stored = (
            await db_session.execute(select(Trip).where(Trip.id == trip.id))
        ).scalar_one()
        # The demo route spans roughly 8 km end to end.
        assert 5_000 < stored.distance_meters < 15_000

    async def test_an_implausible_gps_jump_does_not_corrupt_the_odometer(
        self, db_session, redis_client, integration_settings, tenant_a
    ) -> None:
        """Odometer error is cumulative and irreversible.

        A glitch that teleports a vehicle 400 km in two seconds must contribute
        nothing, even though the reading itself is still stored.
        """
        trip = await start_trip(db_session, tenant_a, with_route=False)
        service = build_pipeline(db_session, redis_client, integration_settings)
        base = datetime.now(timezone.utc)
        longitude, latitude = DEMO_ROUTE_POINTS[0]

        await service.ingest(
            topic_vehicle_id=tenant_a.vehicle.id,
            payload=payload(latitude, longitude, timestamp=_iso_offset(base, 0)),
        )
        await db_session.commit()
        # Two seconds later, four degrees of latitude away.
        await service.ingest(
            topic_vehicle_id=tenant_a.vehicle.id,
            payload=payload(latitude + 4.0, longitude, timestamp=_iso_offset(base, 2)),
        )
        await db_session.commit()

        stored = (
            await db_session.execute(select(Trip).where(Trip.id == trip.id))
        ).scalar_one()
        assert stored.telemetry_count == 2  # the reading is kept
        assert stored.distance_meters == 0.0  # its contribution is not

    async def test_out_of_order_presence_updates_do_not_move_the_marker_backwards(
        self, db_session, redis_client, integration_settings, tenant_a
    ) -> None:
        """Telemetry can arrive out of order (two processors, or a device
        flushing a buffer after reconnect). Presence means "the newest thing we
        know", so a late reading must update nothing.
        """
        await start_trip(db_session, tenant_a, with_route=False)
        service = build_pipeline(db_session, redis_client, integration_settings)
        base = datetime.now(timezone.utc)
        newest_lon, newest_lat = DEMO_ROUTE_POINTS[-1]
        older_lon, older_lat = DEMO_ROUTE_POINTS[0]

        await service.ingest(
            topic_vehicle_id=tenant_a.vehicle.id,
            payload=payload(newest_lat, newest_lon, timestamp=_iso_offset(base, 0)),
        )
        await db_session.commit()
        await service.ingest(
            topic_vehicle_id=tenant_a.vehicle.id,
            payload=payload(older_lat, older_lon, timestamp=_iso_offset(base, -120)),
        )
        await db_session.commit()
        await db_session.refresh(tenant_a.vehicle)

        assert tenant_a.vehicle.last_latitude == pytest.approx(newest_lat)


def _iso_offset(base: datetime, seconds: int) -> str:
    from datetime import timedelta

    return (base + timedelta(seconds=seconds)).isoformat()


#: A point roughly 1 km east of the demo route corridor — comfortably past the
#: 150 m threshold, so the deviation is unambiguous rather than borderline.
OFF_ROUTE_LON = DEMO_ROUTE_POINTS[1][0] + 0.010
OFF_ROUTE_LAT = DEMO_ROUTE_POINTS[1][1]


async def open_deviations(session, trip_id) -> list[RouteDeviation]:  # noqa: ANN001
    result = await session.execute(
        select(RouteDeviation).where(
            RouteDeviation.trip_id == trip_id, RouteDeviation.resolved_at.is_(None)
        )
    )
    return list(result.scalars().all())


async def alerts_for(session, trip_id) -> list[Alert]:  # noqa: ANN001
    result = await session.execute(
        select(Alert).where(Alert.trip_id == trip_id).order_by(Alert.created_at)
    )
    return list(result.scalars().all())


class TestDeviationDetection:
    async def test_on_route_telemetry_raises_nothing(
        self, db_session, redis_client, integration_settings, tenant_a
    ) -> None:
        trip = await start_trip(db_session, tenant_a, with_route=True)
        service = build_pipeline(db_session, redis_client, integration_settings)

        for longitude, latitude in DEMO_ROUTE_POINTS:
            result = await service.ingest(
                topic_vehicle_id=tenant_a.vehicle.id,
                payload=payload(latitude, longitude),
            )
            await db_session.commit()
            assert result.off_route is False

        assert await open_deviations(db_session, trip.id) == []
        assert await alerts_for(db_session, trip.id) == []

    async def test_route_distance_is_stored_on_each_reading(
        self, db_session, redis_client, integration_settings, tenant_a
    ) -> None:
        """Stored rather than recomputed, so the history view can colour the trail
        by deviation without re-running geometry for every point.
        """
        trip = await start_trip(db_session, tenant_a, with_route=True)
        service = build_pipeline(db_session, redis_client, integration_settings)
        longitude, latitude = DEMO_ROUTE_POINTS[0]

        await service.ingest(
            topic_vehicle_id=tenant_a.vehicle.id, payload=payload(latitude, longitude)
        )
        await db_session.commit()

        row = (
            await db_session.execute(
                select(TelemetryReadingRow).where(TelemetryReadingRow.trip_id == trip.id)
            )
        ).scalar_one()
        assert row.route_distance_meters is not None
        assert row.route_distance_meters < 50  # on the route

    async def test_a_trip_without_a_route_records_no_distance(
        self, db_session, redis_client, integration_settings, tenant_a
    ) -> None:
        """Deviation detection is optional: a trip may legitimately have no plan,
        and requiring one would mean a fleet cannot move until someone uploads a
        KML.
        """
        trip = await start_trip(db_session, tenant_a, with_route=False)
        service = build_pipeline(db_session, redis_client, integration_settings)
        longitude, latitude = DEMO_ROUTE_POINTS[0]

        result = await service.ingest(
            topic_vehicle_id=tenant_a.vehicle.id, payload=payload(latitude, longitude)
        )
        await db_session.commit()

        assert result.route_distance_meters is None
        assert result.off_route is False
        assert await alerts_for(db_session, trip.id) == []

    async def test_crossing_the_threshold_opens_one_episode_and_alerts(
        self, db_session, redis_client, integration_settings, tenant_a
    ) -> None:
        trip = await start_trip(db_session, tenant_a, with_route=True)
        service = build_pipeline(db_session, redis_client, integration_settings)

        on_lon, on_lat = DEMO_ROUTE_POINTS[0]
        await service.ingest(
            topic_vehicle_id=tenant_a.vehicle.id, payload=payload(on_lat, on_lon)
        )
        await db_session.commit()

        result = await service.ingest(
            topic_vehicle_id=tenant_a.vehicle.id,
            payload=payload(OFF_ROUTE_LAT, OFF_ROUTE_LON),
        )
        await db_session.commit()

        assert result.off_route is True
        assert result.route_distance_meters > integration_settings.DEVIATION_THRESHOLD_METERS

        episodes = await open_deviations(db_session, trip.id)
        assert len(episodes) == 1
        assert episodes[0].detected_distance_meters == pytest.approx(
            result.route_distance_meters, rel=1e-6
        )

        raised = await alerts_for(db_session, trip.id)
        assert len(raised) == 1
        assert raised[0].alert_type == "ROUTE_DEVIATION"
        assert raised[0].severity == "WARNING"
        # An email job was prepared for the worker to deliver.
        assert result.effects.email_jobs

    async def test_staying_off_route_does_not_raise_more_alerts(
        self, db_session, redis_client, integration_settings, tenant_a
    ) -> None:
        """The email-storm guard, and the headline requirement.

        Twenty readings 1 km off route produce exactly one alert, because alerts
        fire on the ON_ROUTE to DEVIATED *edge* — not on each reading. This is
        correctness from the state machine, not throttling.
        """
        trip = await start_trip(db_session, tenant_a, with_route=True)
        service = build_pipeline(db_session, redis_client, integration_settings)

        on_lon, on_lat = DEMO_ROUTE_POINTS[0]
        await service.ingest(
            topic_vehicle_id=tenant_a.vehicle.id, payload=payload(on_lat, on_lon)
        )
        await db_session.commit()

        for index in range(20):
            await service.ingest(
                topic_vehicle_id=tenant_a.vehicle.id,
                payload=payload(
                    OFF_ROUTE_LAT + index * 0.0005, OFF_ROUTE_LON + index * 0.0005
                ),
            )
            await db_session.commit()

        assert len(await alerts_for(db_session, trip.id)) == 1
        assert len(await open_deviations(db_session, trip.id)) == 1

    async def test_the_episode_widens_as_the_excursion_worsens(
        self, db_session, redis_client, integration_settings, tenant_a
    ) -> None:
        """One episode spans the whole excursion, with max_distance_meters
        growing — which is what makes the alerts-per-trip count meaningful.
        """
        trip = await start_trip(db_session, tenant_a, with_route=True)
        service = build_pipeline(db_session, redis_client, integration_settings)

        on_lon, on_lat = DEMO_ROUTE_POINTS[0]
        await service.ingest(
            topic_vehicle_id=tenant_a.vehicle.id, payload=payload(on_lat, on_lon)
        )
        await db_session.commit()

        for offset in (0.010, 0.020, 0.030):
            await service.ingest(
                topic_vehicle_id=tenant_a.vehicle.id,
                payload=payload(OFF_ROUTE_LAT, DEMO_ROUTE_POINTS[1][0] + offset),
            )
            await db_session.commit()

        episode = (await open_deviations(db_session, trip.id))[0]
        assert episode.max_distance_meters > episode.detected_distance_meters

    async def test_returning_to_route_resolves_the_episode(
        self, db_session, redis_client, integration_settings, tenant_a
    ) -> None:
        trip = await start_trip(db_session, tenant_a, with_route=True)
        service = build_pipeline(db_session, redis_client, integration_settings)
        on_lon, on_lat = DEMO_ROUTE_POINTS[1]

        await service.ingest(
            topic_vehicle_id=tenant_a.vehicle.id, payload=payload(on_lat, on_lon)
        )
        await db_session.commit()
        await service.ingest(
            topic_vehicle_id=tenant_a.vehicle.id,
            payload=payload(OFF_ROUTE_LAT, OFF_ROUTE_LON),
        )
        await db_session.commit()
        assert len(await open_deviations(db_session, trip.id)) == 1

        result = await service.ingest(
            topic_vehicle_id=tenant_a.vehicle.id, payload=payload(on_lat, on_lon)
        )
        await db_session.commit()

        assert result.off_route is False
        assert await open_deviations(db_session, trip.id) == []
        # A return is recorded in the timeline but never emailed.
        raised = await alerts_for(db_session, trip.id)
        assert [a.alert_type for a in raised] == ["ROUTE_DEVIATION", "ROUTE_RETURN"]
        assert raised[1].delivery_status == "NOT_APPLICABLE"

    async def test_deviating_again_after_returning_raises_a_new_alert(
        self, db_session, redis_client, integration_settings, tenant_a
    ) -> None:
        """The final step of the requirement.

        Out, back, out again must produce two deviation alerts — which only works
        because the return clears the Redis cooldown as well as closing the
        episode.
        """
        trip = await start_trip(db_session, tenant_a, with_route=True)
        service = build_pipeline(db_session, redis_client, integration_settings)
        on_lon, on_lat = DEMO_ROUTE_POINTS[1]

        sequence = [
            (on_lat, on_lon),
            (OFF_ROUTE_LAT, OFF_ROUTE_LON),
            (OFF_ROUTE_LAT, OFF_ROUTE_LON + 0.002),
            (on_lat, on_lon),
            (OFF_ROUTE_LAT, OFF_ROUTE_LON),
        ]
        for latitude, longitude in sequence:
            await service.ingest(
                topic_vehicle_id=tenant_a.vehicle.id,
                payload=payload(latitude, longitude),
            )
            await db_session.commit()

        deviation_alerts = [
            a
            for a in await alerts_for(db_session, trip.id)
            if a.alert_type == "ROUTE_DEVIATION"
        ]
        assert len(deviation_alerts) == 2
        # Both were genuinely queued for email, not suppressed.
        assert all(a.delivery_status == "PENDING" for a in deviation_alerts)

    async def test_stopping_the_trip_resolves_an_open_episode(
        self, db_session, redis_client, integration_settings, tenant_a
    ) -> None:
        """Otherwise the partial unique index would block any future episode for
        this trip, and the dashboard would show an excursion that never ends.
        """
        trip = await start_trip(db_session, tenant_a, with_route=True)
        service = build_pipeline(db_session, redis_client, integration_settings)
        on_lon, on_lat = DEMO_ROUTE_POINTS[1]

        await service.ingest(
            topic_vehicle_id=tenant_a.vehicle.id, payload=payload(on_lat, on_lon)
        )
        await db_session.commit()
        await service.ingest(
            topic_vehicle_id=tenant_a.vehicle.id,
            payload=payload(OFF_ROUTE_LAT, OFF_ROUTE_LON),
        )
        await db_session.commit()
        assert len(await open_deviations(db_session, trip.id)) == 1

        await trip_service_for(db_session).stop_trip(
            principal=principal_for(tenant_a),
            scope=TenantScope.for_organization(tenant_a.id),
            vehicle_id=tenant_a.vehicle.id,
        )
        await db_session.commit()

        assert await open_deviations(db_session, trip.id) == []

    async def test_the_deviation_counter_is_maintained(
        self, db_session, redis_client, integration_settings, tenant_a
    ) -> None:
        trip = await start_trip(db_session, tenant_a, with_route=True)
        service = build_pipeline(db_session, redis_client, integration_settings)
        on_lon, on_lat = DEMO_ROUTE_POINTS[1]

        for latitude, longitude in [
            (on_lat, on_lon),
            (OFF_ROUTE_LAT, OFF_ROUTE_LON),
            (on_lat, on_lon),
            (OFF_ROUTE_LAT, OFF_ROUTE_LON),
        ]:
            await service.ingest(
                topic_vehicle_id=tenant_a.vehicle.id,
                payload=payload(latitude, longitude),
            )
            await db_session.commit()

        stored = (
            await db_session.execute(select(Trip).where(Trip.id == trip.id))
        ).scalar_one()
        assert stored.deviation_count == 2
        assert (
            stored.max_deviation_meters
            > integration_settings.DEVIATION_THRESHOLD_METERS
        )


class TestAlertEmailDeduplication:
    async def test_a_second_deviation_inside_the_cooldown_is_suppressed(
        self, db_session, redis_client, integration_settings, tenant_a
    ) -> None:
        """Layer two of the dedup design.

        Episode edges alone are defeated by a vehicle oscillating across the
        threshold, so a Redis cooldown caps email volume per trip regardless of
        how the state moves. The alert is still *recorded* — SUPPRESSED is a
        first-class outcome, not a dropped alert.
        """
        from app.core.config import Settings

        settings = Settings(
            **{
                **integration_settings.model_dump(),
                "DEVIATION_ALERT_COOLDOWN_SECONDS": 3600,
            }
        )
        trip = await start_trip(db_session, tenant_a, with_route=True)
        service = build_pipeline(db_session, redis_client, settings)
        on_lon, on_lat = DEMO_ROUTE_POINTS[1]

        for latitude, longitude in [
            (on_lat, on_lon),
            (OFF_ROUTE_LAT, OFF_ROUTE_LON),
            (on_lat, on_lon),
            (OFF_ROUTE_LAT, OFF_ROUTE_LON),
        ]:
            await service.ingest(
                topic_vehicle_id=tenant_a.vehicle.id,
                payload=payload(latitude, longitude),
            )
            await db_session.commit()

        deviation_alerts = [
            a
            for a in await alerts_for(db_session, trip.id)
            if a.alert_type == "ROUTE_DEVIATION"
        ]
        assert len(deviation_alerts) == 2
        statuses = [a.delivery_status for a in deviation_alerts]
        assert statuses[0] == "PENDING"
        assert statuses[1] == "SUPPRESSED"

    async def test_alerts_are_addressed_only_to_the_owning_tenant(
        self, db_session, redis_client, integration_settings, tenant_a, tenant_b
    ) -> None:
        """The recipient list is derived from the organization of the *vehicle*,
        so an alert can never be addressed to another customer staff.
        """
        await start_trip(db_session, tenant_a, with_route=True)
        service = build_pipeline(db_session, redis_client, integration_settings)
        on_lon, on_lat = DEMO_ROUTE_POINTS[1]

        await service.ingest(
            topic_vehicle_id=tenant_a.vehicle.id, payload=payload(on_lat, on_lon)
        )
        await db_session.commit()
        result = await service.ingest(
            topic_vehicle_id=tenant_a.vehicle.id,
            payload=payload(OFF_ROUTE_LAT, OFF_ROUTE_LON),
        )
        await db_session.commit()

        assert result.effects.email_jobs
        recipients = set(result.effects.email_jobs[0].recipients)
        assert recipients == {tenant_a.admin.email, tenant_a.user.email}
        assert tenant_b.admin.email not in recipients
        assert tenant_b.user.email not in recipients

    async def test_the_live_event_carries_the_resolved_tenant(
        self, db_session, redis_client, integration_settings, tenant_a
    ) -> None:
        """The WebSocket layer re-checks this value against the socket tenant
        before writing, so it must be the organization resolved from the vehicle
        row rather than anything the payload claimed.
        """
        await start_trip(db_session, tenant_a, with_route=True)
        service = build_pipeline(db_session, redis_client, integration_settings)
        on_lon, on_lat = DEMO_ROUTE_POINTS[0]

        result = await service.ingest(
            topic_vehicle_id=tenant_a.vehicle.id,
            payload=payload(on_lat, on_lon, organization_id=str(uuid.uuid4())),
        )
        await db_session.commit()

        telemetry_events = [
            e for e in result.effects.live_events if e["type"] == "telemetry"
        ]
        assert len(telemetry_events) == 1
        assert telemetry_events[0]["organization_id"] == str(tenant_a.id)
