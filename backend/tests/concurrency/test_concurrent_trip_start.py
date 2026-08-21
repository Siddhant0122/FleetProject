"""Two simultaneous Start Trip requests must produce exactly one active trip.

This is the test the brief asks for by name, and it needs a real PostgreSQL: the
guarantee lives in a partial unique index and a row lock, neither of which a fake
can reproduce honestly.

The suite proves the invariant from three angles, which together answer the
"application-level check vs database-level guarantee" question:

1. ``TestConcurrentStartThroughTheService`` — N tasks call ``TripService`` at
   once, each in its own session and therefore its own transaction. Exactly one
   succeeds; every loser gets a clean ``DuplicateActiveTripError``. This is the
   production path.
2. ``TestTheIndexAloneIsSufficient`` — the same race with the row lock and the
   application check removed, driving raw INSERTs. It still cannot produce two
   active trips, which shows the index is the guarantee and the lock only
   improves the error.
3. ``TestWithoutTheIndex`` — the control. With the index dropped, naive
   check-then-insert DOES produce two active trips. Without this, (1) and (2)
   would not prove the index is what is doing the work.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.core.exceptions import AppError, DuplicateActiveTripError
from app.domain.organizations.tenant import TenantScope
from app.domain.trips.state_machine import TripStatus
from app.domain.users.principal import Principal
from app.domain.users.roles import Role
from app.models.trip import Trip
from app.repositories.deviation_repository import DeviationRepository
from app.repositories.route_repository import RouteRepository
from app.repositories.trip_repository import TripRepository
from app.repositories.vehicle_repository import VehicleRepository
from app.services.trip_service import TripService
from tests.conftest import requires_postgres

pytestmark = [requires_postgres, pytest.mark.concurrency]

CONCURRENCY = 8


def _principal(tenant) -> Principal:  # noqa: ANN001
    return Principal(
        user_id=tenant.user.id,
        role=Role.ORG_USER,
        organization_id=tenant.id,
        email=tenant.user.email,
    )


def _service(session):  # noqa: ANN001, ANN202
    return TripService(
        TripRepository(session),
        VehicleRepository(session),
        RouteRepository(session),
        DeviationRepository(session),
    )


async def _count_running(session, vehicle_id: uuid.UUID) -> int:  # noqa: ANN001
    result = await session.execute(
        select(func.count())
        .select_from(Trip)
        .where(Trip.vehicle_id == vehicle_id, Trip.status == TripStatus.RUNNING.value)
    )
    return int(result.scalar_one())


class TestConcurrentStartThroughTheService:
    async def test_exactly_one_of_eight_concurrent_starts_succeeds(
        self, session_factory: async_sessionmaker, tenant_a, db_session
    ) -> None:
        vehicle_id = tenant_a.vehicle.id
        principal = _principal(tenant_a)
        scope = TenantScope.for_organization(tenant_a.id)

        async def attempt() -> str:
            """One independent request: its own session, its own transaction."""
            async with session_factory() as session:
                try:
                    await _service(session).start_trip(
                        principal=principal,
                        scope=scope,
                        vehicle_id=vehicle_id,
                        planned_route_id=None,
                        notes=None,
                    )
                    await session.commit()
                    return "created"
                except DuplicateActiveTripError:
                    await session.rollback()
                    return "duplicate"
                except Exception as exc:  # noqa: BLE001
                    await session.rollback()
                    return f"error:{type(exc).__name__}"

        results = await asyncio.gather(*(attempt() for _ in range(CONCURRENCY)))

        created = results.count("created")
        duplicates = results.count("duplicate")
        unexpected = [r for r in results if r.startswith("error:")]

        assert unexpected == [], f"unexpected failures: {unexpected}"
        assert created == 1, f"expected exactly one winner, got {created}: {results}"
        assert duplicates == CONCURRENCY - 1

        # And the database agrees.
        assert await _count_running(db_session, vehicle_id) == 1

    async def test_every_loser_gets_a_409_not_a_500(
        self, session_factory: async_sessionmaker, tenant_a
    ) -> None:
        """Error quality matters.

        The losers must receive a specific domain error, not a leaked
        IntegrityError that the API would render as a 500 and a client could not
        act on.
        """
        vehicle_id = tenant_a.vehicle.id
        principal = _principal(tenant_a)
        scope = TenantScope.for_organization(tenant_a.id)
        captured: list[Exception] = []

        async def attempt() -> None:
            async with session_factory() as session:
                try:
                    await _service(session).start_trip(
                        principal=principal,
                        scope=scope,
                        vehicle_id=vehicle_id,
                        planned_route_id=None,
                        notes=None,
                    )
                    await session.commit()
                except Exception as exc:  # noqa: BLE001
                    await session.rollback()
                    captured.append(exc)

        await asyncio.gather(*(attempt() for _ in range(CONCURRENCY)))

        assert len(captured) == CONCURRENCY - 1
        for exc in captured:
            assert isinstance(exc, DuplicateActiveTripError)
            assert isinstance(exc, AppError)
            assert exc.status_code == 409
            assert exc.error_code == "duplicate_active_trip"

    async def test_different_vehicles_do_not_contend(
        self, session_factory: async_sessionmaker, tenant_a, db_session
    ) -> None:
        """The lock is on the vehicle row and the index is per-vehicle, so two
        different vehicles start concurrently without blocking or colliding.

        A coarser lock (a table lock, or an advisory lock keyed by organization)
        would serialise the whole fleet and this test would still pass while
        throughput quietly collapsed — so it asserts both vehicles succeed.
        """
        principal = _principal(tenant_a)
        scope = TenantScope.for_organization(tenant_a.id)
        vehicle_ids = [v.id for v in tenant_a.vehicles]
        assert len(vehicle_ids) >= 2

        async def start(vehicle_id: uuid.UUID) -> str:
            async with session_factory() as session:
                await _service(session).start_trip(
                    principal=principal,
                    scope=scope,
                    vehicle_id=vehicle_id,
                    planned_route_id=None,
                    notes=None,
                )
                await session.commit()
                return "created"

        results = await asyncio.gather(*(start(v) for v in vehicle_ids))

        assert results == ["created"] * len(vehicle_ids)
        for vehicle_id in vehicle_ids:
            assert await _count_running(db_session, vehicle_id) == 1

    async def test_stop_racing_a_start_leaves_a_consistent_state(
        self, session_factory: async_sessionmaker, tenant_a, db_session
    ) -> None:
        """A stop racing a start must never leave two active trips.

        Whichever order they land in, the end state is consistent: either the
        stop won and the start created a fresh trip, or the start lost and the
        original trip is finished. Both are acceptable; two running trips is not.
        """
        vehicle_id = tenant_a.vehicle.id
        principal = _principal(tenant_a)
        scope = TenantScope.for_organization(tenant_a.id)

        async with session_factory() as session:
            await _service(session).start_trip(
                principal=principal,
                scope=scope,
                vehicle_id=vehicle_id,
                planned_route_id=None,
                notes=None,
            )
            await session.commit()

        async def stop() -> str:
            async with session_factory() as session:
                try:
                    await _service(session).stop_trip(
                        principal=principal, scope=scope, vehicle_id=vehicle_id
                    )
                    await session.commit()
                    return "stopped"
                except AppError:
                    await session.rollback()
                    return "stop-rejected"

        async def start() -> str:
            async with session_factory() as session:
                try:
                    await _service(session).start_trip(
                        principal=principal,
                        scope=scope,
                        vehicle_id=vehicle_id,
                        planned_route_id=None,
                        notes=None,
                    )
                    await session.commit()
                    return "started"
                except AppError:
                    await session.rollback()
                    return "start-rejected"

        await asyncio.gather(stop(), start())

        assert await _count_running(db_session, vehicle_id) <= 1

    async def test_concurrent_stops_produce_one_ended_at(
        self, session_factory: async_sessionmaker, tenant_a, db_session
    ) -> None:
        """Repeated Stop Trip must not corrupt state.

        The transition is a compare-and-set, so N concurrent stops perform one
        UPDATE and the recorded ended_at is never moved forward by a later
        duplicate.
        """
        vehicle_id = tenant_a.vehicle.id
        principal = _principal(tenant_a)
        scope = TenantScope.for_organization(tenant_a.id)

        async with session_factory() as session:
            trip = await _service(session).start_trip(
                principal=principal,
                scope=scope,
                vehicle_id=vehicle_id,
                planned_route_id=None,
                notes=None,
            )
            await session.commit()
            trip_id = trip.id

        async def stop() -> str:
            async with session_factory() as session:
                try:
                    _, already = await _service(session).stop_trip_by_id(
                        principal=principal, scope=scope, trip_id=trip_id
                    )
                    await session.commit()
                    return "already" if already else "stopped"
                except AppError:
                    await session.rollback()
                    return "rejected"

        results = await asyncio.gather(*(stop() for _ in range(CONCURRENCY)))

        # At most one caller performed the transition; the rest observed it done.
        assert results.count("stopped") <= 1
        assert "rejected" not in results

        stored = (
            await db_session.execute(select(Trip).where(Trip.id == trip_id))
        ).scalar_one()
        assert stored.status == TripStatus.COMPLETED.value
        assert stored.ended_at is not None
        assert await _count_running(db_session, vehicle_id) == 0


async def _naive_insert(session, tenant_id, vehicle_id, barrier) -> str:  # noqa: ANN001
    """Check-then-insert with NO row lock and NO service-layer guard.

    This is the implementation the brief warns about: it reads the current state
    and then inserts, with nothing preventing the state from changing in between.

    The ``barrier`` makes the interleaving **deterministic**. An earlier version
    used ``asyncio.sleep`` and hoped the event loop would interleave the two
    tasks; in practice one racer committed before the other ran its check, so the
    application-level check caught it and the test failed. Worse, it failed in
    the direction that *hides* the bug — a passing run would have looked like
    proof when it was really proof that no race occurred. An explicit barrier
    guarantees both racers complete their check before either writes, which is
    exactly the condition under test.
    """
    from datetime import datetime, timezone

    existing = (
        await session.execute(
            select(func.count())
            .select_from(Trip)
            .where(
                Trip.vehicle_id == vehicle_id,
                Trip.status == TripStatus.RUNNING.value,
            )
        )
    ).scalar_one()

    # Both racers have now read the same snapshot: neither sees a RUNNING trip.
    await barrier.wait()

    if existing:
        return "duplicate-detected-in-app"

    session.add(
        Trip(
            organization_id=tenant_id,
            vehicle_id=vehicle_id,
            status=TripStatus.RUNNING.value,
            started_at=datetime.now(timezone.utc),
        )
    )
    try:
        await session.commit()
        return "inserted"
    except Exception:  # noqa: BLE001 - the unique violation, if the index exists
        await session.rollback()
        return "rejected-by-database"


class TestTheIndexAloneIsSufficient:
    """The application check removed entirely; only the index remains.

    This is the half of the comparison that shows where the guarantee actually
    lives.
    """

    async def test_naive_check_then_insert_still_cannot_double_insert(
        self, session_factory: async_sessionmaker, tenant_a, db_session
    ) -> None:
        vehicle_id = tenant_a.vehicle.id

        barrier = asyncio.Barrier(2)

        async def racer() -> str:
            async with session_factory() as session:
                return await _naive_insert(
                    session, tenant_a.id, vehicle_id, barrier
                )

        results = await asyncio.gather(racer(), racer())

        # Both passed the application-level check (that is the point), so the
        # database had to be the thing that stopped the second write.
        assert results.count("inserted") == 1, results
        assert results.count("rejected-by-database") == 1, results
        assert await _count_running(db_session, vehicle_id) == 1


class TestWithoutTheIndex:
    """The control.

    With the partial unique index dropped, the same naive code produces two
    active trips for one vehicle. Without this test, the two above would not
    establish that the *index* is what prevents it — they would be consistent
    with "the race never actually happens".
    """

    async def test_dropping_the_index_allows_two_active_trips(
        self, session_factory: async_sessionmaker, db_engine, tenant_a, db_session
    ) -> None:
        vehicle_id = tenant_a.vehicle.id

        async with db_engine.begin() as connection:
            await connection.execute(
                text("DROP INDEX uq_trips_one_active_per_vehicle")
            )
        try:

            barrier = asyncio.Barrier(2)

            async def racer() -> str:
                async with session_factory() as session:
                    return await _naive_insert(
                        session, tenant_a.id, vehicle_id, barrier
                    )

            results = await asyncio.gather(racer(), racer())

            # The corruption the index exists to prevent, demonstrated.
            assert results.count("inserted") == 2, results
            assert await _count_running(db_session, vehicle_id) == 2
        finally:
            # Always restore the index. Note the DELETE first: this test has
            # deliberately created duplicate RUNNING trips, and CREATE UNIQUE
            # INDEX fails while they exist — so without the cleanup the restore
            # silently fails and every later test runs without the guarantee.
            # (That is not hypothetical: it is what happened on the first real
            # run of this suite, and test_the_index_is_restored_afterwards is
            # what caught it.)
            async with db_engine.begin() as connection:
                await connection.execute(
                    text(
                        "DELETE FROM trips WHERE vehicle_id = :vid "
                        "AND status = 'RUNNING'"
                    ),
                    {"vid": vehicle_id},
                )
                await connection.execute(
                    text(
                        "CREATE UNIQUE INDEX uq_trips_one_active_per_vehicle "
                        "ON trips (vehicle_id) WHERE status = 'RUNNING'"
                    )
                )

    async def test_the_index_is_restored_afterwards(
        self, session_factory: async_sessionmaker, tenant_a, db_session
    ) -> None:
        """Guards the guard: if the restore above ever failed, this fails loudly
        instead of every later concurrency test silently becoming meaningless.
        """
        vehicle_id = tenant_a.vehicle.id

        barrier = asyncio.Barrier(2)

        async def racer() -> str:
            async with session_factory() as session:
                return await _naive_insert(
                    session, tenant_a.id, vehicle_id, barrier
                )

        results = await asyncio.gather(racer(), racer())
        assert results.count("inserted") == 1, results
        assert await _count_running(db_session, vehicle_id) == 1
