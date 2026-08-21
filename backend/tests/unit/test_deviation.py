"""The route-deviation state machine.

The requirement being tested, verbatim from the brief:

    deviate         -> send alert
    stay outside    -> do not repeatedly email
    return to route -> reset
    deviate again   -> new alert

Each of those is a test below, plus the hysteresis behaviour that stops GPS
jitter at the boundary from producing a stream of alerts.
"""

from __future__ import annotations

import pytest

from app.domain.routes.deviation import (
    DeviationAction,
    DeviationState,
    evaluate,
)

THRESHOLD = 150.0
HYSTERESIS = 100.0
#: With the values above, returning to ON_ROUTE requires <= 50 m.
CLEAR_BELOW = THRESHOLD - HYSTERESIS


def _evaluate(distance: float, previous: DeviationState):
    return evaluate(
        distance_meters=distance,
        previous_state=previous,
        threshold_meters=THRESHOLD,
        clear_hysteresis_meters=HYSTERESIS,
    )


class TestTheBriefsScenario:
    def test_step_1_deviating_opens_an_episode_and_alerts(self) -> None:
        decision = _evaluate(200.0, DeviationState.ON_ROUTE)
        assert decision.action is DeviationAction.OPEN
        assert decision.state is DeviationState.DEVIATED
        assert decision.should_alert is True

    def test_step_2_staying_outside_does_not_alert_again(self) -> None:
        """This is the email-storm guard, and it is a *state* property rather
        than a throttle: a vehicle parked 2 km off route never re-crosses the
        edge, so it never alerts again no matter how long it sits there.
        """
        for distance in (200.0, 500.0, 2000.0, 180.0, 151.0):
            decision = _evaluate(distance, DeviationState.DEVIATED)
            assert decision.action is DeviationAction.CONTINUE
            assert decision.should_alert is False
            assert decision.state is DeviationState.DEVIATED

    def test_step_3_returning_to_route_resets(self) -> None:
        decision = _evaluate(10.0, DeviationState.DEVIATED)
        assert decision.action is DeviationAction.CLOSE
        assert decision.state is DeviationState.ON_ROUTE
        assert decision.should_alert is False

    def test_step_4_deviating_again_produces_a_new_alert(self) -> None:
        decision = _evaluate(300.0, DeviationState.ON_ROUTE)
        assert decision.action is DeviationAction.OPEN
        assert decision.should_alert is True

    def test_full_sequence_produces_exactly_two_alerts(self) -> None:
        """The whole scenario end to end: out, far out, back, out again.

        Twelve readings, two alerts.  That ratio is the point of the design.
        """
        distances = [
            5.0, 20.0, 40.0,          # on route
            200.0,                     # deviate  -> alert 1
            400.0, 900.0, 250.0,       # still out -> silent
            30.0,                      # returned
            10.0,                      # on route
            600.0,                     # deviate  -> alert 2
            700.0,                     # still out -> silent
            5.0,                       # returned
        ]
        state = DeviationState.ON_ROUTE
        alerts = 0
        for distance in distances:
            decision = _evaluate(distance, state)
            state = decision.state
            if decision.should_alert:
                alerts += 1
        assert alerts == 2
        assert state is DeviationState.ON_ROUTE


class TestHysteresis:
    def test_exactly_at_the_threshold_is_still_on_route(self) -> None:
        """Strictly greater-than. A vehicle at exactly the corridor edge is
        inside it, so the threshold reads as "up to 150 m is fine".
        """
        assert _evaluate(THRESHOLD, DeviationState.ON_ROUTE).action is DeviationAction.NONE

    def test_one_metre_over_deviates(self) -> None:
        assert (
            _evaluate(THRESHOLD + 1, DeviationState.ON_ROUTE).action
            is DeviationAction.OPEN
        )

    def test_dropping_just_below_the_threshold_does_not_clear(self) -> None:
        """The gap that stops flapping.

        A vehicle hovering at 140 m with GPS noise would otherwise cross the
        edge repeatedly. It must get back inside 50 m to be considered on route.
        """
        for distance in (149.0, 120.0, 60.0, CLEAR_BELOW + 1):
            decision = _evaluate(distance, DeviationState.DEVIATED)
            assert decision.action is DeviationAction.CONTINUE, f"at {distance} m"
            assert decision.state is DeviationState.DEVIATED

    def test_at_the_clear_boundary_it_clears(self) -> None:
        assert (
            _evaluate(CLEAR_BELOW, DeviationState.DEVIATED).action
            is DeviationAction.CLOSE
        )

    def test_jitter_at_the_boundary_produces_one_alert_not_many(self) -> None:
        """Simulates GPS noise straddling the threshold.

        Without hysteresis this sequence alerts on every upward crossing.
        """
        jitter = [148.0, 152.0, 149.0, 153.0, 147.0, 155.0, 146.0, 151.0]
        state = DeviationState.ON_ROUTE
        alerts = 0
        for distance in jitter:
            decision = _evaluate(distance, state)
            state = decision.state
            if decision.should_alert:
                alerts += 1
        assert alerts == 1


class TestOnRouteStaysQuiet:
    @pytest.mark.parametrize("distance", [0.0, 1.0, 50.0, 149.9, 150.0])
    def test_no_action_while_inside(self, distance: float) -> None:
        decision = _evaluate(distance, DeviationState.ON_ROUTE)
        assert decision.action is DeviationAction.NONE
        assert decision.should_alert is False
        assert decision.is_off_route is False


class TestConfigurationValidation:
    def test_hysteresis_must_be_smaller_than_the_threshold(self) -> None:
        """A hysteresis >= threshold makes the clear condition negative, so a
        deviation could never resolve and the vehicle would be stuck DEVIATED
        forever.  Caught here and, for the deployed config, at boot by
        ``Settings``.
        """
        with pytest.raises(ValueError, match="smaller than"):
            evaluate(
                distance_meters=10.0,
                previous_state=DeviationState.DEVIATED,
                threshold_meters=100.0,
                clear_hysteresis_meters=100.0,
            )

    def test_zero_hysteresis_is_allowed(self) -> None:
        """Valid, if flap-prone: clearing then just requires being back inside
        the threshold.  Permitted because an operator may genuinely want it.
        """
        decision = evaluate(
            distance_meters=100.0,
            previous_state=DeviationState.DEVIATED,
            threshold_meters=150.0,
            clear_hysteresis_meters=0.0,
        )
        assert decision.action is DeviationAction.CLOSE


class TestDecisionPayload:
    def test_carries_the_distance_and_threshold(self) -> None:
        """The alert email quotes both numbers, so the decision must carry them
        rather than the caller re-deriving them.
        """
        decision = _evaluate(275.5, DeviationState.ON_ROUTE)
        assert decision.distance_meters == 275.5
        assert decision.threshold_meters == THRESHOLD
