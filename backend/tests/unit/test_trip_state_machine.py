"""The trip state machine.

Pure logic, so these tests need no fixtures, no database and no event loop —
which is exactly why the state machine was factored out of the service.
"""

from __future__ import annotations

import pytest

from app.domain.trips.state_machine import (
    ACTIVE_STATUSES,
    TripStateError,
    TripStatus,
    TripTransition,
    allowed_transitions,
    can_transition,
    next_state,
)


class TestValidTransitions:
    def test_not_started_can_start(self) -> None:
        assert next_state(TripStatus.NOT_STARTED, TripTransition.START) is TripStatus.RUNNING

    def test_running_can_stop(self) -> None:
        assert next_state(TripStatus.RUNNING, TripTransition.STOP) is TripStatus.COMPLETED

    def test_not_started_can_cancel(self) -> None:
        assert (
            next_state(TripStatus.NOT_STARTED, TripTransition.CANCEL)
            is TripStatus.CANCELLED
        )


class TestInvalidTransitions:
    """Every rejection must be a *specific*, actionable error — not a silent
    no-op and not a generic exception.
    """

    @pytest.mark.parametrize(
        ("state", "transition"),
        [
            # Double start: the case the concurrency guarantee also protects.
            (TripStatus.RUNNING, TripTransition.START),
            # Stop before start.
            (TripStatus.NOT_STARTED, TripTransition.STOP),
            # Re-stopping a finished trip.
            (TripStatus.COMPLETED, TripTransition.STOP),
            (TripStatus.COMPLETED, TripTransition.START),
            (TripStatus.COMPLETED, TripTransition.CANCEL),
            # A cancelled trip is terminal.
            (TripStatus.CANCELLED, TripTransition.START),
            (TripStatus.CANCELLED, TripTransition.STOP),
            # Cancelling something already under way is not a valid shortcut for
            # stopping it — the trip happened and must be recorded as completed.
            (TripStatus.RUNNING, TripTransition.CANCEL),
        ],
    )
    def test_rejected(self, state: TripStatus, transition: TripTransition) -> None:
        assert not can_transition(state, transition)
        with pytest.raises(TripStateError) as exc_info:
            next_state(state, transition)
        message = str(exc_info.value)
        # The message must name both the current state and what was attempted;
        # "invalid transition" alone gives an operator nothing to act on.
        assert state.value in message
        assert transition.value in message


class TestTerminalStates:
    @pytest.mark.parametrize(
        "state", [TripStatus.COMPLETED, TripStatus.CANCELLED]
    )
    def test_terminal_states_have_no_transitions(self, state: TripStatus) -> None:
        assert state.is_terminal
        assert allowed_transitions(state) == frozenset()

    @pytest.mark.parametrize("state", [TripStatus.NOT_STARTED, TripStatus.RUNNING])
    def test_non_terminal_states_have_transitions(self, state: TripStatus) -> None:
        assert not state.is_terminal
        assert allowed_transitions(state)


class TestTripGate:
    """``accepts_telemetry`` is the trip gate the brief requires: nothing written
    before start, nothing after stop.
    """

    def test_only_running_accepts_telemetry(self) -> None:
        assert TripStatus.RUNNING.accepts_telemetry is True

    @pytest.mark.parametrize(
        "state",
        [TripStatus.NOT_STARTED, TripStatus.COMPLETED, TripStatus.CANCELLED],
    )
    def test_every_other_state_refuses_telemetry(self, state: TripStatus) -> None:
        assert state.accepts_telemetry is False

    def test_active_statuses_matches_the_gate(self) -> None:
        """The set used by the partial unique index and the one used by the gate
        must agree.  If they diverge, a vehicle could accept telemetry for a trip
        the uniqueness constraint does not consider active.
        """
        assert ACTIVE_STATUSES == frozenset(
            s for s in TripStatus if s.accepts_telemetry
        )


class TestReachability:
    def test_every_state_is_reachable(self) -> None:
        """Guards against a decorative enum member.

        NOT_STARTED is the initial state; the rest must be reachable by some
        sequence of transitions, or the enum is claiming a state the system
        cannot actually produce.
        """
        reachable = {TripStatus.NOT_STARTED}
        frontier = [TripStatus.NOT_STARTED]
        while frontier:
            state = frontier.pop()
            for transition in allowed_transitions(state):
                target = next_state(state, transition)
                if target not in reachable:
                    reachable.add(target)
                    frontier.append(target)
        assert reachable == set(TripStatus)

    def test_completed_is_reachable_only_through_running(self) -> None:
        predecessors = [
            state
            for state in TripStatus
            for transition in allowed_transitions(state)
            if next_state(state, transition) is TripStatus.COMPLETED
        ]
        assert predecessors == [TripStatus.RUNNING]
