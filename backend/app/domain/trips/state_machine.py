"""Trip lifecycle as an explicit state machine.

Why not booleans
----------------
``is_started`` + ``is_finished`` admits four states, one of which
(finished but not started) is nonsense, and nothing stops code from producing
it.  An enum plus a transition table makes the illegal states unrepresentable
and gives every rejection a specific, testable error.

    NOT_STARTED ──start──▶ RUNNING ──stop──▶ COMPLETED
         │                                       ▲
         └──────────────cancel───────────────────┘ (to CANCELLED, terminal)

This module is deliberately dependency-free: no SQLAlchemy, no FastAPI, no
Redis.  It is pure logic, so the unit tests for it need no fixtures at all
(``tests/unit/test_trip_state_machine.py``).

Note on the spec: the brief lists NOT_STARTED as a state while also describing
"start trip" as the creating action.  Both are supported — a trip may be
pre-created for a vehicle (NOT_STARTED, e.g. dispatch assigns a planned route in
advance) and started later, or created already RUNNING by the start endpoint.
One transition table governs both paths, so there is no second implementation to
keep in sync.  CANCELLED exists so a pre-created trip that never happens can
leave the NOT_STARTED set without pretending it ran.
"""

from __future__ import annotations

from enum import Enum


class TripStatus(str, Enum):
    NOT_STARTED = "NOT_STARTED"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    CANCELLED = "CANCELLED"

    @property
    def is_terminal(self) -> bool:
        return self in _TERMINAL

    @property
    def accepts_telemetry(self) -> bool:
        """The trip gate.

        The brief is explicit: nothing is written before start, nothing after
        stop.  Persistence of a telemetry reading is conditional on this
        property being true for the trip it would attach to.
        """
        return self is TripStatus.RUNNING


class TripTransition(str, Enum):
    START = "start"
    STOP = "stop"
    CANCEL = "cancel"


_TERMINAL: frozenset[TripStatus] = frozenset(
    {TripStatus.COMPLETED, TripStatus.CANCELLED}
)

# (from_state, transition) -> to_state.  The single source of truth.
_TRANSITIONS: dict[tuple[TripStatus, TripTransition], TripStatus] = {
    (TripStatus.NOT_STARTED, TripTransition.START): TripStatus.RUNNING,
    (TripStatus.NOT_STARTED, TripTransition.CANCEL): TripStatus.CANCELLED,
    (TripStatus.RUNNING, TripTransition.STOP): TripStatus.COMPLETED,
}

#: States in which a vehicle is considered occupied.  Exactly one trip per
#: vehicle may be in this set at a time — enforced by a partial unique index.
ACTIVE_STATUSES: frozenset[TripStatus] = frozenset({TripStatus.RUNNING})


class TripStateError(Exception):
    """Raised for an illegal transition; mapped to 409 by the service layer."""

    def __init__(self, current: TripStatus, transition: TripTransition) -> None:
        self.current = current
        self.transition = transition
        allowed = sorted(t.value for t in allowed_transitions(current))
        super().__init__(
            f"cannot {transition.value} a trip in state {current.value}; "
            f"allowed transitions from {current.value}: {allowed or 'none (terminal)'}"
        )


def allowed_transitions(state: TripStatus) -> frozenset[TripTransition]:
    return frozenset(t for (s, t) in _TRANSITIONS if s == state)


def can_transition(state: TripStatus, transition: TripTransition) -> bool:
    return (state, transition) in _TRANSITIONS


def next_state(state: TripStatus, transition: TripTransition) -> TripStatus:
    """Apply a transition or raise ``TripStateError``.

    ``NOT_STARTED --start--> RUNNING`` and ``RUNNING --stop--> COMPLETED`` are
    the only forward moves; everything else — double start, stop before start,
    re-stopping a completed trip — raises.  Idempotency of *stop* is handled one
    layer up (``TripService``): a stop request against an already-COMPLETED trip
    that the same caller just stopped returns the existing trip rather than
    calling into this function, because "already done" is success for a retried
    request but a genuine error for a fresh one.
    """
    try:
        return _TRANSITIONS[(state, transition)]
    except KeyError:
        raise TripStateError(state, transition) from None
