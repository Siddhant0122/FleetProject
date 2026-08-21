"""Vehicle online/offline determination.

Why this is derived, never stored as a boolean
----------------------------------------------
A stored ``online`` flag is wrong the moment a device stops talking, because
nobody is there to write ``false`` — the event that should flip it is the
*absence* of an event.  Keeping a boolean truthful needs a sweeper job whose
only purpose is to correct a column we can compute for free.

So the vehicle row stores one fact the device actually asserts —
``last_seen_at`` — and presence is a pure function of that fact and the clock.

Threshold: 60 s (``VEHICLE_OFFLINE_THRESHOLD_SECONDS``)
-------------------------------------------------------
Devices publish every ~2 s, so 60 s is ~30 consecutive missed messages.  That
is comfortably past any single dropped packet, MQTT reconnect (paho backs off in
seconds), or API redeploy, which is what prevents the marker-flickering the
brief calls out.  It is still short enough that a genuinely dead device shows as
offline within about a minute.

A three-state model (ONLINE / STALE / OFFLINE) exists rather than two so the UI
can show "signal degrading" without the badge oscillating: STALE is a visual
warning band, and only OFFLINE is treated as "not reporting".  Both bands are
computed from the same timestamp, so there is no extra state to keep consistent.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from enum import Enum

#: A vehicle is STALE once it has missed this fraction of the offline window.
STALE_FRACTION = 0.5


class PresenceState(str, Enum):
    ONLINE = "ONLINE"
    STALE = "STALE"
    OFFLINE = "OFFLINE"
    NEVER_SEEN = "NEVER_SEEN"


def evaluate_presence(
    last_seen_at: datetime | None,
    offline_threshold_seconds: int,
    now: datetime | None = None,
) -> PresenceState:
    """Classify a vehicle from its last heartbeat.

    ``now`` is injectable so the unit tests are deterministic instead of
    sleeping.  A naive ``last_seen_at`` is assumed UTC: every timestamp this
    application writes is ``TIMESTAMPTZ``, but a value rehydrated by a driver
    that dropped the tzinfo must not raise inside a read path.
    """
    if last_seen_at is None:
        return PresenceState.NEVER_SEEN

    now = now or datetime.now(timezone.utc)
    if last_seen_at.tzinfo is None:
        last_seen_at = last_seen_at.replace(tzinfo=timezone.utc)

    age = now - last_seen_at
    offline_after = timedelta(seconds=offline_threshold_seconds)

    # Clock skew on the device can put last_seen_at slightly in the future.
    # That is a healthy heartbeat, not a paradox.
    if age < timedelta(0):
        return PresenceState.ONLINE
    if age >= offline_after:
        return PresenceState.OFFLINE
    if age >= offline_after * STALE_FRACTION:
        return PresenceState.STALE
    return PresenceState.ONLINE


def seconds_since_seen(
    last_seen_at: datetime | None, now: datetime | None = None
) -> float | None:
    if last_seen_at is None:
        return None
    now = now or datetime.now(timezone.utc)
    if last_seen_at.tzinfo is None:
        last_seen_at = last_seen_at.replace(tzinfo=timezone.utc)
    return max(0.0, (now - last_seen_at).total_seconds())
