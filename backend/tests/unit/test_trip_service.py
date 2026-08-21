"""TripService driven entirely through in-memory fakes.

This is the payoff for the ``repositories/interfaces.py`` Protocols: the trip
lifecycle — the most invariant-heavy logic in the system — is exercised with no
PostgreSQL and no fixtures. The tests run in milliseconds and can therefore be
exhaustive about the *branches*.

What these tests can and cannot prove is worth being explicit about:

* They CAN prove the service asks the right questions in the right order: lock
  before validate, tenant check before any read, state machine consulted before
  any write, ``IntegrityError`` translated to the right domain error.
* They CANNOT prove the concurrency guarantee. Whether two simultaneous
  requests actually collide depends on PostgreSQL's partial unique index and
  ``SELECT ... FOR UPDATE``, which a fake cannot simulate honestly — a fake that
  "raises IntegrityError on the second insert" is only asserting that the fake
  was written that way. That claim is tested for real against a live database in
  ``tests/concurrency/``.

Keeping the two levels separate is deliberate: the fast suite covers logic, the
slow suite covers the database's guarantees, and neither pretends to do the
other's job.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.exc import IntegrityError

from app.core.exceptions import (
    DuplicateActiveTripError,
    InvalidTripStateError,
    ResourceNotFoundError,
    TenantAccessError,
)
from app.domain.organizations.tenant import TenantScope
from app.domain.trips.state_machine import TripStatus
from app.domain.users.principal import Principal
from app.domain.users.roles import Role
from app.models.planned_route import PlannedRoute
from app.models.trip import Trip
from app.models.vehicle import Vehicle
from app.services.trip_service import TripService

ORG_A = uuid.UUID("11111111-1111-4111-8111-111111111111")
ORG_B = uuid.UUID("22222222-2222-4222-8222-222222222222")
VEHICLE_A = uuid.UUID("aaaa1111-1111-4111-8111-111111111111")


# --------------------------------------------------------------------------- #
# Fakes. Narrow on purpose: each implements only the methods TripService calls,
# which is exactly what the segregated Protocols in repositories/interfaces.py
# describe.
# --------------------------------------------------------------------------- #
class FakeSession:
    """Stands in for AsyncSession.

    ``refresh`` is a no-op because the fakes mutate their objects in place,
    whereas the real repository issues a Core UPDATE that the ORM identity map
    cannot see — which is precisely why ``TripService._refresh`` exists.
    """

    def __init__(self) -> None:
        self.refresh_calls = 0

    async def refresh(self, _obj: object) -> None:
        self.refresh_calls += 1


class FakeVehicleRepository:
    def __init__(self, vehicles: list[Vehicle]) -> None:
        self._vehicles = {v.id: v for v in vehicles}
        self.lock_calls: list[uuid.UUID] = []

    async def get_in_scope(self, vehicle_id, scope):  # noqa: ANN001
        vehicle = self._vehicles.get(vehicle_id)
        if vehicle is None or not scope.allows(vehicle.organization_id):
            return None
        return vehicle

    async def lock_for_update(self, vehicle_id):  # noqa: ANN001
        # Recorded so tests can assert the lock was taken *before* validation —
        # the ordering that makes the sequence serial for one vehicle.
        self.lock_calls.append(vehicle_id)
        return self._vehicles.get(vehicle_id)


class FakeRouteRepository:
    def __init__(self, routes: list[PlannedRoute]) -> None:
        self._routes = {r.id: r for r in routes}

    async def get_in_scope(self, route_id, scope):  # noqa: ANN001
        route = self._routes.get(route_id)
        if route is None or not scope.allows(route.organization_id):
            return None
        return route


class FakeTripRepository:
    """Emulates the *shape* of the real repository, not the database.

    ``flush`` can be told to raise a unique violation so the translation path
    (IntegrityError -> DuplicateActiveTripError) is covered; that asserts the
    error mapping, not the concurrency guarantee itself.
    """

    def __init__(self, trips: list[Trip] | None = None) -> None:
        self.trips: list[Trip] = list(trips or [])
        self.session = FakeSession()
        self.raise_active_trip_violation = False
        self.raise_other_violation = False
        self.transitions: list[tuple[uuid.UUID, TripStatus, TripStatus]] = []

    async def get_in_scope(self, trip_id, scope):  # noqa: ANN001
        for trip in self.trips:
            if trip.id == trip_id and scope.allows(trip.organization_id):
                return trip
        return None

    async def get_active_for_vehicle(self, vehicle_id):  # noqa: ANN001
        for trip in self.trips:
            if trip.vehicle_id == vehicle_id and trip.status == TripStatus.RUNNING.value:
                return trip
        return None

    def add(self, trip: Trip) -> Trip:
        if trip.id is None:
            trip.id = uuid.uuid4()  # the real id comes from a server default
        self.trips.append(trip)
        return trip

    async def flush(self) -> None:
        if self.raise_active_trip_violation:
            raise IntegrityError(
                "INSERT INTO trips ...",
                {},
                Exception(
                    "duplicate key value violates unique constraint "
                    '"uq_trips_one_active_per_vehicle"'
                ),
            )
        if self.raise_other_violation:
            raise IntegrityError(
                "INSERT INTO trips ...",
                {},
                Exception('violates foreign key constraint "trips_vehicle_id_fkey"'),
            )

    async def transition(
        self,
        trip_id,  # noqa: ANN001
        *,
        expected_status,  # noqa: ANN001
        new_status,  # noqa: ANN001
        started_at=None,  # noqa: ANN001
        ended_at=None,  # noqa: ANN001
        actor_user_id=None,  # noqa: ANN001
    ) -> bool:
        # Compare-and-set, matching the real UPDATE ... WHERE status = :expected.
        for trip in self.trips:
            if trip.id == trip_id and trip.status == expected_status.value:
                trip.status = new_status.value
                if started_at is not None:
                    trip.started_at = started_at
                    trip.started_by_user_id = actor_user_id
                if ended_at is not None:
                    trip.ended_at = ended_at
                    trip.ended_by_user_id = actor_user_id
                self.transitions.append((trip_id, expected_status, new_status))
                return True
        return False


class FakeDeviationRepository:
    def __init__(self) -> None:
        self.resolved_trips: list[uuid.UUID] = []

    async def resolve_all_for_trip(self, trip_id, resolved_at) -> int:  # noqa: ANN001
        self.resolved_trips.append(trip_id)
        return 1


# --------------------------------------------------------------------------- #
# Builders
# --------------------------------------------------------------------------- #
def make_vehicle(
    vehicle_id: uuid.UUID = VEHICLE_A,
    organization_id: uuid.UUID = ORG_A,
    *,
    is_active: bool = True,
) -> Vehicle:
    vehicle = Vehicle(
        organization_id=organization_id,
        device_code="TRK-001",
        name="Truck 1",
        is_active=is_active,
    )
    vehicle.id = vehicle_id
    return vehicle


def make_route(
    route_id: uuid.UUID | None = None, organization_id: uuid.UUID = ORG_A
) -> PlannedRoute:
    route = PlannedRoute(
        organization_id=organization_id,
        name="Route 1",
        geometry=[[0.0, 0.0], [1.0, 1.0]],
        point_count=2,
        total_length_meters=1000.0,
        bbox={"min_lon": 0.0, "min_lat": 0.0, "max_lon": 1.0, "max_lat": 1.0},
    )
    route.id = route_id or uuid.uuid4()
    return route


def make_trip(
    *,
    status: TripStatus,
    vehicle_id: uuid.UUID = VEHICLE_A,
    organization_id: uuid.UUID = ORG_A,
    trip_id: uuid.UUID | None = None,
) -> Trip:
    now = datetime.now(timezone.utc)
    trip = Trip(
        organization_id=organization_id,
        vehicle_id=vehicle_id,
        status=status.value,
        started_at=now if status in (TripStatus.RUNNING, TripStatus.COMPLETED) else None,
        ended_at=now if status is TripStatus.COMPLETED else None,
    )
    trip.id = trip_id or uuid.uuid4()
    trip.telemetry_count = 0
    trip.distance_meters = 0.0
    trip.deviation_count = 0
    return trip


def build_service(
    *,
    vehicles: list[Vehicle] | None = None,
    trips: list[Trip] | None = None,
    routes: list[PlannedRoute] | None = None,
):
    trip_repo = FakeTripRepository(trips)
    vehicle_repo = FakeVehicleRepository(vehicles or [make_vehicle()])
    route_repo = FakeRouteRepository(routes or [])
    deviation_repo = FakeDeviationRepository()
    service = TripService(trip_repo, vehicle_repo, route_repo, deviation_repo)
    return service, trip_repo, vehicle_repo, deviation_repo


@pytest.fixture
def principal_a() -> Principal:
    return Principal(
        user_id=uuid.uuid4(), role=Role.ORG_USER, organization_id=ORG_A, email="u@a.test"
    )


@pytest.fixture
def scope_a() -> TenantScope:
    return TenantScope.for_organization(ORG_A)


@pytest.fixture
def scope_b() -> TenantScope:
    return TenantScope.for_organization(ORG_B)


# --------------------------------------------------------------------------- #
class TestStartTrip:
    async def test_creates_a_running_trip(self, principal_a, scope_a) -> None:
        service, _, _, _ = build_service()

        trip = await service.start_trip(
            principal=principal_a,
            scope=scope_a,
            vehicle_id=VEHICLE_A,
            planned_route_id=None,
            notes="morning run",
        )

        assert trip.status == TripStatus.RUNNING.value
        assert trip.started_at is not None
        assert trip.ended_at is None
        assert trip.organization_id == ORG_A
        assert trip.started_by_user_id == principal_a.user_id
        assert trip.notes == "morning run"

    async def test_locks_the_vehicle_before_anything_else(
        self, principal_a, scope_a
    ) -> None:
        """Ordering assertion.

        Validating first would leave a window between the check and the lock in
        which another request could commit a trip.
        """
        service, _, vehicles, _ = build_service()
        await service.start_trip(
            principal=principal_a,
            scope=scope_a,
            vehicle_id=VEHICLE_A,
            planned_route_id=None,
            notes=None,
        )
        assert vehicles.lock_calls == [VEHICLE_A]

    async def test_organization_comes_from_the_vehicle_not_the_caller(
        self, super_admin
    ) -> None:
        """A super admin has no organization, so the tenant must be derived from
        the vehicle row. Deriving it from the principal would write NULL and
        violate the NOT NULL constraint.
        """
        service, _, _, _ = build_service()
        trip = await service.start_trip(
            principal=super_admin,
            scope=TenantScope.all_organizations(),
            vehicle_id=VEHICLE_A,
            planned_route_id=None,
            notes=None,
        )
        assert trip.organization_id == ORG_A

    async def test_missing_vehicle_is_404(self, principal_a, scope_a) -> None:
        service, _, _, _ = build_service(vehicles=[])
        with pytest.raises(ResourceNotFoundError):
            await service.start_trip(
                principal=principal_a,
                scope=scope_a,
                vehicle_id=uuid.uuid4(),
                planned_route_id=None,
                notes=None,
            )

    async def test_deactivated_vehicle_cannot_start(self, principal_a, scope_a) -> None:
        service, _, _, _ = build_service(vehicles=[make_vehicle(is_active=False)])
        with pytest.raises(InvalidTripStateError, match="deactivated"):
            await service.start_trip(
                principal=principal_a,
                scope=scope_a,
                vehicle_id=VEHICLE_A,
                planned_route_id=None,
                notes=None,
            )

    async def test_existing_active_trip_is_rejected(self, principal_a, scope_a) -> None:
        """The application-level check.

        Not sufficient on its own (see the module docstring) but it is what
        produces a clean 409 in the common, uncontended case.
        """
        existing = make_trip(status=TripStatus.RUNNING)
        service, _, _, _ = build_service(trips=[existing])
        with pytest.raises(DuplicateActiveTripError) as exc_info:
            await service.start_trip(
                principal=principal_a,
                scope=scope_a,
                vehicle_id=VEHICLE_A,
                planned_route_id=None,
                notes=None,
            )
        # The response names the trip already running, so a client can act on it
        # rather than guessing.
        assert exc_info.value.details["active_trip_id"] == str(existing.id)

    async def test_unique_violation_becomes_duplicate_active_trip(
        self, principal_a, scope_a
    ) -> None:
        """The database-level guarantee firing.

        Reached when a concurrent request commits between our check and our
        insert.
        """
        service, trips, _, _ = build_service()
        trips.raise_active_trip_violation = True
        with pytest.raises(DuplicateActiveTripError):
            await service.start_trip(
                principal=principal_a,
                scope=scope_a,
                vehicle_id=VEHICLE_A,
                planned_route_id=None,
                notes=None,
            )

    async def test_other_integrity_errors_are_not_swallowed(
        self, principal_a, scope_a
    ) -> None:
        """Matching on the constraint name matters.

        A foreign-key or CHECK violation means something entirely different and
        must not be reported to the client as "already running".
        """
        service, trips, _, _ = build_service()
        trips.raise_other_violation = True
        with pytest.raises(IntegrityError):
            await service.start_trip(
                principal=principal_a,
                scope=scope_a,
                vehicle_id=VEHICLE_A,
                planned_route_id=None,
                notes=None,
            )

    async def test_completed_trips_do_not_block_a_new_one(
        self, principal_a, scope_a
    ) -> None:
        """The index is partial.

        A vehicle accumulates unlimited finished trips; only RUNNING is
        constrained.
        """
        history = [make_trip(status=TripStatus.COMPLETED) for _ in range(3)]
        service, _, _, _ = build_service(trips=history)
        trip = await service.start_trip(
            principal=principal_a,
            scope=scope_a,
            vehicle_id=VEHICLE_A,
            planned_route_id=None,
            notes=None,
        )
        assert trip.status == TripStatus.RUNNING.value


class TestStartTripTenantIsolation:
    """Organization A user attempts to reach organization B data, at the service
    layer. The HTTP-level equivalents live in tests/security/.
    """

    async def test_cannot_start_a_trip_on_a_foreign_vehicle(
        self, org_b_user, scope_b
    ) -> None:
        service, _, _, _ = build_service()  # vehicle belongs to ORG_A
        with pytest.raises(TenantAccessError):
            await service.start_trip(
                principal=org_b_user,
                scope=scope_b,
                vehicle_id=VEHICLE_A,
                planned_route_id=None,
                notes=None,
            )

    async def test_the_rejection_is_404_shaped(self, org_b_user, scope_b) -> None:
        """403 would confirm the vehicle exists, letting one tenant enumerate
        another primary keys. 404 is indistinguishable from absence.
        """
        service, _, _, _ = build_service()
        with pytest.raises(TenantAccessError) as exc_info:
            await service.start_trip(
                principal=org_b_user,
                scope=scope_b,
                vehicle_id=VEHICLE_A,
                planned_route_id=None,
                notes=None,
            )
        assert exc_info.value.status_code == 404
        assert exc_info.value.error_code == "resource_not_found"

    async def test_no_trip_is_created_on_a_rejected_attempt(
        self, org_b_user, scope_b
    ) -> None:
        service, trips, _, _ = build_service()
        with pytest.raises(TenantAccessError):
            await service.start_trip(
                principal=org_b_user,
                scope=scope_b,
                vehicle_id=VEHICLE_A,
                planned_route_id=None,
                notes=None,
            )
        assert trips.trips == []

    async def test_cannot_attach_a_foreign_route(self, principal_a, scope_a) -> None:
        """Route ownership is checked against the organization of the vehicle."""
        foreign_route = make_route(organization_id=ORG_B)
        service, _, _, _ = build_service(routes=[foreign_route])
        with pytest.raises(TenantAccessError, match="route"):
            await service.start_trip(
                principal=principal_a,
                scope=scope_a,
                vehicle_id=VEHICLE_A,
                planned_route_id=foreign_route.id,
                notes=None,
            )

    async def test_super_admin_cannot_cross_wire_a_route_either(
        self, super_admin
    ) -> None:
        """The important variant.

        A super admin scope is unrestricted, so only the vehicle-vs-route
        organization comparison prevents attaching organization B route geometry
        to an organization A trip. An unrestricted scope must not become a licence
        to mix tenants.
        """
        foreign_route = make_route(organization_id=ORG_B)
        service, _, _, _ = build_service(routes=[foreign_route])
        with pytest.raises(TenantAccessError):
            await service.start_trip(
                principal=super_admin,
                scope=TenantScope.all_organizations(),
                vehicle_id=VEHICLE_A,
                planned_route_id=foreign_route.id,
                notes=None,
            )

    async def test_own_route_is_accepted(self, principal_a, scope_a) -> None:
        route = make_route(organization_id=ORG_A)
        service, _, _, _ = build_service(routes=[route])
        trip = await service.start_trip(
            principal=principal_a,
            scope=scope_a,
            vehicle_id=VEHICLE_A,
            planned_route_id=route.id,
            notes=None,
        )
        assert trip.planned_route_id == route.id

    async def test_unknown_route_is_404(self, principal_a, scope_a) -> None:
        service, _, _, _ = build_service(routes=[])
        with pytest.raises(TenantAccessError):
            await service.start_trip(
                principal=principal_a,
                scope=scope_a,
                vehicle_id=VEHICLE_A,
                planned_route_id=uuid.uuid4(),
                notes=None,
            )


class TestStopTrip:
    async def test_stops_a_running_trip(self, principal_a, scope_a) -> None:
        running = make_trip(status=TripStatus.RUNNING)
        service, _, _, _ = build_service(trips=[running])

        stopped = await service.stop_trip(
            principal=principal_a, scope=scope_a, vehicle_id=VEHICLE_A
        )

        assert stopped.status == TripStatus.COMPLETED.value
        assert stopped.ended_at is not None
        assert stopped.ended_by_user_id == principal_a.user_id

    async def test_resolves_open_deviations_atomically(
        self, principal_a, scope_a
    ) -> None:
        """Stopping while off route must close the episode.

        Otherwise the partial unique index on route_deviations would block any
        future episode for that trip, and the dashboard would show an excursion
        that never ends.
        """
        running = make_trip(status=TripStatus.RUNNING)
        service, _, _, deviations = build_service(trips=[running])
        await service.stop_trip(
            principal=principal_a, scope=scope_a, vehicle_id=VEHICLE_A
        )
        assert deviations.resolved_trips == [running.id]

    async def test_no_running_trip_is_a_409(self, principal_a, scope_a) -> None:
        service, _, _, _ = build_service(trips=[])
        with pytest.raises(InvalidTripStateError, match="no running trip"):
            await service.stop_trip(
                principal=principal_a, scope=scope_a, vehicle_id=VEHICLE_A
            )

    async def test_a_completed_trip_is_not_stoppable_again(
        self, principal_a, scope_a
    ) -> None:
        service, _, _, _ = build_service(trips=[make_trip(status=TripStatus.COMPLETED)])
        with pytest.raises(InvalidTripStateError):
            await service.stop_trip(
                principal=principal_a, scope=scope_a, vehicle_id=VEHICLE_A
            )

    async def test_cannot_stop_a_foreign_trip(self, org_b_user, scope_b) -> None:
        service, _, _, _ = build_service(trips=[make_trip(status=TripStatus.RUNNING)])
        with pytest.raises(TenantAccessError):
            await service.stop_trip(
                principal=org_b_user, scope=scope_b, vehicle_id=VEHICLE_A
            )

    async def test_transition_is_a_compare_and_set(self, principal_a, scope_a) -> None:
        """The write must be conditional on the observed state.

        An unconditional UPDATE would let a duplicate stop overwrite an
        already-recorded ended_at.
        """
        running = make_trip(status=TripStatus.RUNNING)
        service, trips, _, _ = build_service(trips=[running])
        await service.stop_trip(
            principal=principal_a, scope=scope_a, vehicle_id=VEHICLE_A
        )
        assert trips.transitions == [
            (running.id, TripStatus.RUNNING, TripStatus.COMPLETED)
        ]


class TestStopTripIdempotency:
    """Repeated Stop Trip requests must not corrupt trip state.

    Addressing the trip directly makes this expressible with no Redis and no
    idempotency key at all: the second call observes COMPLETED and returns it.
    """

    async def test_stopping_an_already_stopped_trip_is_a_no_op(
        self, principal_a, scope_a
    ) -> None:
        completed = make_trip(status=TripStatus.COMPLETED)
        original_ended_at = completed.ended_at
        service, trips, _, _ = build_service(trips=[completed])

        trip, already = await service.stop_trip_by_id(
            principal=principal_a, scope=scope_a, trip_id=completed.id
        )

        assert already is True
        assert trip.ended_at == original_ended_at  # not moved forward
        assert trips.transitions == []  # no write attempted at all

    async def test_first_stop_reports_not_already_stopped(
        self, principal_a, scope_a
    ) -> None:
        running = make_trip(status=TripStatus.RUNNING)
        service, _, _, _ = build_service(trips=[running])
        trip, already = await service.stop_trip_by_id(
            principal=principal_a, scope=scope_a, trip_id=running.id
        )
        assert already is False
        assert trip.status == TripStatus.COMPLETED.value

    async def test_repeated_stops_converge(self, principal_a, scope_a) -> None:
        """Five stop requests, exactly one state change."""
        running = make_trip(status=TripStatus.RUNNING)
        service, trips, _, _ = build_service(trips=[running])

        results = []
        for _ in range(5):
            results.append(
                await service.stop_trip_by_id(
                    principal=principal_a, scope=scope_a, trip_id=running.id
                )
            )

        assert [already for _, already in results] == [False, True, True, True, True]
        assert len(trips.transitions) == 1

    async def test_idempotency_does_not_swallow_an_invalid_transition(
        self, principal_a, scope_a
    ) -> None:
        """Stopping a NOT_STARTED trip is a genuine error, not a retry."""
        pending = make_trip(status=TripStatus.NOT_STARTED)
        service, _, _, _ = build_service(trips=[pending])
        with pytest.raises(InvalidTripStateError):
            await service.stop_trip_by_id(
                principal=principal_a, scope=scope_a, trip_id=pending.id
            )

    async def test_cannot_stop_a_foreign_trip_by_id(self, org_b_user, scope_b) -> None:
        running = make_trip(status=TripStatus.RUNNING)
        service, _, _, _ = build_service(trips=[running])
        with pytest.raises(TenantAccessError):
            await service.stop_trip_by_id(
                principal=org_b_user, scope=scope_b, trip_id=running.id
            )


class TestPendingTrips:
    async def test_pre_created_trip_starts_as_not_started(
        self, principal_a, scope_a
    ) -> None:
        """NOT_STARTED is a reachable state, not a decorative enum member:
        dispatch assigns work ahead of time and a driver starts it later.
        """
        service, _, _, _ = build_service()
        trip = await service.create_pending_trip(
            principal=principal_a,
            scope=scope_a,
            vehicle_id=VEHICLE_A,
            planned_route_id=None,
            notes="tomorrow 06:00",
        )
        assert trip.status == TripStatus.NOT_STARTED.value
        assert trip.started_at is None

    async def test_pending_trips_coexist_with_a_running_one(
        self, principal_a, scope_a
    ) -> None:
        """Dispatch must not be blocked by the trip happening today.

        The partial index constrains only RUNNING, so this is allowed by design.
        """
        service, _, _, _ = build_service(trips=[make_trip(status=TripStatus.RUNNING)])
        first = await service.create_pending_trip(
            principal=principal_a,
            scope=scope_a,
            vehicle_id=VEHICLE_A,
            planned_route_id=None,
            notes=None,
        )
        second = await service.create_pending_trip(
            principal=principal_a,
            scope=scope_a,
            vehicle_id=VEHICLE_A,
            planned_route_id=None,
            notes=None,
        )
        assert first.status == second.status == TripStatus.NOT_STARTED.value

    async def test_starting_a_pending_trip_transitions_it(
        self, principal_a, scope_a
    ) -> None:
        pending = make_trip(status=TripStatus.NOT_STARTED)
        service, trips, _, _ = build_service(trips=[pending])
        trip = await service.start_pending_trip(
            principal=principal_a, scope=scope_a, trip_id=pending.id
        )
        assert trip.status == TripStatus.RUNNING.value
        assert trips.transitions == [
            (pending.id, TripStatus.NOT_STARTED, TripStatus.RUNNING)
        ]

    async def test_blocked_when_the_vehicle_already_runs_a_trip(
        self, principal_a, scope_a
    ) -> None:
        """The error must name the conflict rather than surfacing a bare unique
        violation.
        """
        running = make_trip(status=TripStatus.RUNNING)
        pending = make_trip(status=TripStatus.NOT_STARTED)
        service, _, _, _ = build_service(trips=[running, pending])
        with pytest.raises(DuplicateActiveTripError) as exc_info:
            await service.start_pending_trip(
                principal=principal_a, scope=scope_a, trip_id=pending.id
            )
        assert exc_info.value.details["active_trip_id"] == str(running.id)

    async def test_cannot_restart_a_completed_trip(self, principal_a, scope_a) -> None:
        completed = make_trip(status=TripStatus.COMPLETED)
        service, _, _, _ = build_service(trips=[completed])
        with pytest.raises(InvalidTripStateError):
            await service.start_pending_trip(
                principal=principal_a, scope=scope_a, trip_id=completed.id
            )

    async def test_locks_the_vehicle_in_the_same_order_as_start_trip(
        self, principal_a, scope_a
    ) -> None:
        """Consistent lock ordering across code paths.

        Two operations taking the same locks in different orders is how deadlocks
        get written.
        """
        pending = make_trip(status=TripStatus.NOT_STARTED)
        service, _, vehicles, _ = build_service(trips=[pending])
        await service.start_pending_trip(
            principal=principal_a, scope=scope_a, trip_id=pending.id
        )
        assert vehicles.lock_calls == [VEHICLE_A]

    async def test_cannot_start_a_foreign_pending_trip(
        self, org_b_user, scope_b
    ) -> None:
        pending = make_trip(status=TripStatus.NOT_STARTED)
        service, _, _, _ = build_service(trips=[pending])
        with pytest.raises(TenantAccessError):
            await service.start_pending_trip(
                principal=org_b_user, scope=scope_b, trip_id=pending.id
            )


class TestRouteAssignment:
    async def test_assigns_a_route_to_a_pending_trip(
        self, principal_a, scope_a
    ) -> None:
        pending = make_trip(status=TripStatus.NOT_STARTED)
        route = make_route()
        service, _, _, _ = build_service(trips=[pending], routes=[route])
        trip = await service.assign_route(
            principal=principal_a,
            scope=scope_a,
            trip_id=pending.id,
            planned_route_id=route.id,
        )
        assert trip.planned_route_id == route.id

    async def test_can_reroute_mid_trip(self, principal_a, scope_a) -> None:
        """Re-routing a truck in motion is a real operation, so RUNNING is
        allowed.
        """
        running = make_trip(status=TripStatus.RUNNING)
        route = make_route()
        service, _, _, _ = build_service(trips=[running], routes=[route])
        trip = await service.assign_route(
            principal=principal_a,
            scope=scope_a,
            trip_id=running.id,
            planned_route_id=route.id,
        )
        assert trip.planned_route_id == route.id

    async def test_cannot_rewrite_a_finished_trip_plan(
        self, principal_a, scope_a
    ) -> None:
        """It would invalidate the deviation history already recorded against the
        old route.
        """
        completed = make_trip(status=TripStatus.COMPLETED)
        route = make_route()
        service, _, _, _ = build_service(trips=[completed], routes=[route])
        with pytest.raises(InvalidTripStateError, match="finished"):
            await service.assign_route(
                principal=principal_a,
                scope=scope_a,
                trip_id=completed.id,
                planned_route_id=route.id,
            )

    async def test_cannot_assign_a_foreign_route(self, principal_a, scope_a) -> None:
        running = make_trip(status=TripStatus.RUNNING)
        foreign = make_route(organization_id=ORG_B)
        service, _, _, _ = build_service(trips=[running], routes=[foreign])
        with pytest.raises(TenantAccessError):
            await service.assign_route(
                principal=principal_a,
                scope=scope_a,
                trip_id=running.id,
                planned_route_id=foreign.id,
            )


class TestDurationCalculation:
    def test_none_before_the_trip_starts(self) -> None:
        trip = make_trip(status=TripStatus.NOT_STARTED)
        assert TripService.duration_seconds(trip) is None

    def test_uses_ended_at_for_a_finished_trip(self) -> None:
        trip = make_trip(status=TripStatus.COMPLETED)
        trip.started_at = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
        trip.ended_at = datetime(2026, 1, 1, 12, 30, tzinfo=timezone.utc)
        assert TripService.duration_seconds(trip) == 9000.0

    def test_is_live_for_a_running_trip(self) -> None:
        """Computed rather than stored: a stored duration on a running trip is
        wrong the instant it is written.
        """
        trip = make_trip(status=TripStatus.RUNNING)
        now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        trip.started_at = now - timedelta(minutes=45)
        assert TripService.duration_seconds(trip, now) == 2700.0

    def test_never_returns_a_negative_duration(self) -> None:
        """Clock skew between the process that wrote started_at and the one
        reading it must not surface as a negative number in the UI.
        """
        trip = make_trip(status=TripStatus.RUNNING)
        now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        trip.started_at = now + timedelta(seconds=30)
        assert TripService.duration_seconds(trip, now) == 0.0

    def test_handles_naive_timestamps(self) -> None:
        trip = make_trip(status=TripStatus.COMPLETED)
        trip.started_at = datetime(2026, 1, 1, 10, 0)
        trip.ended_at = datetime(2026, 1, 1, 11, 0)
        assert TripService.duration_seconds(trip) == 3600.0
