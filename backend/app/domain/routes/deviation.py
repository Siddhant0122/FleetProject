"""Route-deviation evaluation as a pure state machine.

The brief's requirement, restated precisely:

    deviate            -> raise one alert
    stay outside       -> raise nothing further
    return to route    -> reset
    deviate again      -> raise a new alert

That is a two-state machine per trip (ON_ROUTE / DEVIATED) plus a *time-based*
cooldown, and the distinction between the two suppression mechanisms is the
interesting part:

* **State transition** suppression is what stops the email storm.  Alerts fire
  on the ``ON_ROUTE -> DEVIATED`` *edge* only.  A vehicle parked 2 km off route
  emitting every 2 seconds produces exactly one alert, forever, because it never
  re-crosses the edge.  This is correctness, not throttling.
* **Cooldown** is a second belt for pathological input: a vehicle oscillating
  across the threshold boundary (GPS jitter near the edge, or a genuine
  in-and-out weave) would otherwise generate one alert per crossing.  The
  cooldown caps email volume per trip regardless of how the state moves.

Hysteresis: leaving requires ``distance > threshold``, returning requires
``distance <= threshold - clear_hysteresis``.  With threshold 150 m and
hysteresis 100 m, a vehicle must get back within 50 m to clear.  Without this
gap, a vehicle sitting at exactly 150 m with ±5 m of GPS noise would flap
between states several times a minute.

Pure module: no I/O.  ``DeviationService`` supplies the persisted state and
performs the effects.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class DeviationState(str, Enum):
    ON_ROUTE = "ON_ROUTE"
    DEVIATED = "DEVIATED"


class DeviationAction(str, Enum):
    NONE = "NONE"
    """On route and staying there — nothing to do."""

    OPEN = "OPEN"
    """Crossed out of the corridor: open a deviation record and alert."""

    CONTINUE = "CONTINUE"
    """Still outside: update max distance on the open record, do not alert."""

    CLOSE = "CLOSE"
    """Came back inside the corridor: resolve the record, reset state."""


@dataclass(frozen=True, slots=True)
class DeviationDecision:
    action: DeviationAction
    state: DeviationState
    distance_meters: float
    threshold_meters: float

    @property
    def should_alert(self) -> bool:
        """Only the outbound edge alerts.  See the module docstring."""
        return self.action is DeviationAction.OPEN

    @property
    def is_off_route(self) -> bool:
        return self.state is DeviationState.DEVIATED


def evaluate(
    *,
    distance_meters: float,
    previous_state: DeviationState,
    threshold_meters: float,
    clear_hysteresis_meters: float,
) -> DeviationDecision:
    """Decide what a single telemetry point means for the trip's route status."""
    if clear_hysteresis_meters >= threshold_meters:
        raise ValueError(
            "clear_hysteresis_meters must be smaller than threshold_meters"
        )
    clear_below = threshold_meters - clear_hysteresis_meters

    if previous_state is DeviationState.ON_ROUTE:
        if distance_meters > threshold_meters:
            action, state = DeviationAction.OPEN, DeviationState.DEVIATED
        else:
            action, state = DeviationAction.NONE, DeviationState.ON_ROUTE
    else:  # currently DEVIATED
        if distance_meters <= clear_below:
            action, state = DeviationAction.CLOSE, DeviationState.ON_ROUTE
        else:
            action, state = DeviationAction.CONTINUE, DeviationState.DEVIATED

    return DeviationDecision(
        action=action,
        state=state,
        distance_meters=distance_meters,
        threshold_meters=threshold_meters,
    )
