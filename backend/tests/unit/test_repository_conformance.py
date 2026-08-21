"""Protocols in ``repositories/interfaces.py`` must match the real repositories.

``typing.Protocol`` is structural, so nothing at runtime notices when a concrete
class drifts away from the interface a service is typed against. Without this
file the Protocols would be decorative comments: a renamed parameter would break
the fakes in ``test_trip_service.py`` while the production code kept working (or
vice versa), and the abstraction would quietly stop meaning anything.

``isinstance`` cannot be used — a non-runtime-checkable Protocol rejects it, and
``runtime_checkable`` only verifies method *names*, not signatures. So the check
here compares the actual call signatures.
"""

from __future__ import annotations

import inspect
from typing import Protocol, get_type_hints

import pytest

from app.repositories import interfaces
from app.repositories.deviation_repository import DeviationRepository
from app.repositories.telemetry_repository import TelemetryRepository
from app.repositories.trip_repository import TripRepository
from app.repositories.user_repository import UserRepository
from app.repositories.vehicle_repository import VehicleRepository

#: (Protocol, concrete class) pairs that services rely on being interchangeable.
CONFORMANCE = [
    (interfaces.VehicleReader, VehicleRepository),
    (interfaces.TripWriter, TripRepository),
    (interfaces.TelemetryWriter, TelemetryRepository),
    (interfaces.DeviationStore, DeviationRepository),
    (interfaces.TripRollupWriter, TripRepository),
    (interfaces.PresenceWriter, VehicleRepository),
    (interfaces.AlertRecipientReader, UserRepository),
]


def _protocol_methods(protocol: type) -> list[str]:
    return [
        name
        for name in dir(protocol)
        if not name.startswith("_")
        and callable(getattr(protocol, name, None))
    ]


@pytest.mark.parametrize(
    ("protocol", "concrete"),
    CONFORMANCE,
    ids=[f"{p.__name__}<-{c.__name__}" for p, c in CONFORMANCE],
)
def test_concrete_repository_implements_every_protocol_method(
    protocol: type, concrete: type
) -> None:
    missing = [
        name for name in _protocol_methods(protocol) if not hasattr(concrete, name)
    ]
    assert not missing, (
        f"{concrete.__name__} is missing {missing}, which {protocol.__name__} "
        "declares. Either the repository lost a method a service depends on, or "
        "the Protocol is stale."
    )


@pytest.mark.parametrize(
    ("protocol", "concrete"),
    CONFORMANCE,
    ids=[f"{p.__name__}<-{c.__name__}" for p, c in CONFORMANCE],
)
def test_signatures_are_compatible(protocol: type, concrete: type) -> None:
    """Parameter names and kinds must match.

    Keyword-only arguments are the ones that matter here: the services call
    these methods with keywords, so a renamed keyword is a runtime TypeError
    that no type checker in this project would catch.
    """
    for name in _protocol_methods(protocol):
        expected = inspect.signature(getattr(protocol, name))
        actual = inspect.signature(getattr(concrete, name))

        expected_kwonly = {
            p.name for p in expected.parameters.values() if p.kind is p.KEYWORD_ONLY
        }
        actual_kwonly = {
            p.name for p in actual.parameters.values() if p.kind is p.KEYWORD_ONLY
        }
        assert expected_kwonly <= actual_kwonly, (
            f"{concrete.__name__}.{name} does not accept keyword-only "
            f"argument(s) {expected_kwonly - actual_kwonly} declared by "
            f"{protocol.__name__}"
        )

        expected_positional = [
            p.name
            for p in expected.parameters.values()
            if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
        ]
        actual_positional = [
            p.name
            for p in actual.parameters.values()
            if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
        ]
        assert expected_positional == actual_positional[: len(expected_positional)], (
            f"{concrete.__name__}.{name} positional parameters "
            f"{actual_positional} do not start with {expected_positional}"
        )


@pytest.mark.parametrize(
    ("protocol", "concrete"),
    CONFORMANCE,
    ids=[f"{p.__name__}<-{c.__name__}" for p, c in CONFORMANCE],
)
def test_async_methods_stay_async(protocol: type, concrete: type) -> None:
    """A Protocol method declared ``async`` that becomes sync (or the reverse) is
    a silent break: the caller awaits something that is not awaitable, or never
    awaits a coroutine that then never runs.
    """
    for name in _protocol_methods(protocol):
        expected_async = inspect.iscoroutinefunction(getattr(protocol, name))
        actual_async = inspect.iscoroutinefunction(getattr(concrete, name))
        assert expected_async == actual_async, (
            f"{concrete.__name__}.{name} async-ness "
            f"({actual_async}) disagrees with {protocol.__name__} ({expected_async})"
        )


def test_no_tenant_owned_repository_exposes_an_unscoped_get() -> None:
    """The brief calls out ``repository.get(vehicle_id)`` as the anti-pattern.

    Enforced structurally: for tenant-owned entities the only single-row read is
    ``get_in_scope``, which cannot be called without a ``TenantScope``. The two
    exceptions are named so they cannot be reached by accident —
    ``get_for_ingestion`` (derives the tenant) and ``lock_for_update`` (must lock
    by primary key before it can filter).
    """
    for repository in (VehicleRepository, TripRepository):
        assert not hasattr(repository, "get"), (
            f"{repository.__name__} exposes a bare get(); tenant-owned reads must "
            "go through get_in_scope(id, scope)"
        )
        assert hasattr(repository, "get_in_scope")


@pytest.mark.parametrize("protocol", [p for p, _ in CONFORMANCE])
def test_protocols_are_actually_protocols(protocol: type) -> None:
    """Guards against someone turning one into a concrete base class, which
    would reintroduce the inheritance coupling these exist to avoid.
    """
    assert issubclass(protocol, Protocol)  # type: ignore[arg-type]
    assert getattr(protocol, "_is_protocol", False) is True
