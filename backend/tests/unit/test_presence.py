"""Vehicle online/offline determination.

Presence is a pure function of ``last_seen_at`` and the clock, which is what
makes it testable without sleeping — the whole reason ``now`` is injectable.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.domain.vehicles.presence import (
    PresenceState,
    evaluate_presence,
    seconds_since_seen,
)

NOW = datetime(2026, 3, 1, 12, 0, 0, tzinfo=timezone.utc)
THRESHOLD = 60


def presence(seconds_ago: float | None) -> PresenceState:
    last_seen = None if seconds_ago is None else NOW - timedelta(seconds=seconds_ago)
    return evaluate_presence(last_seen, THRESHOLD, now=NOW)


class TestStates:
    def test_never_seen_is_distinct_from_offline(self) -> None:
        """"Never reported" and "stopped reporting" are different operational
        situations — one is an uninstalled device, the other is a fault — so the
        UI must be able to tell them apart.
        """
        assert presence(None) is PresenceState.NEVER_SEEN

    @pytest.mark.parametrize("seconds_ago", [0, 1, 15, 29])
    def test_recent_heartbeat_is_online(self, seconds_ago: float) -> None:
        assert presence(seconds_ago) is PresenceState.ONLINE

    @pytest.mark.parametrize("seconds_ago", [30, 45, 59])
    def test_half_way_is_stale(self, seconds_ago: float) -> None:
        """STALE is a warning band, not "not reporting".

        It exists so the UI can show degrading signal without the badge
        oscillating between two states — which is the flicker the brief calls
        out.
        """
        assert presence(seconds_ago) is PresenceState.STALE

    @pytest.mark.parametrize("seconds_ago", [60, 61, 300, 86_400])
    def test_past_the_threshold_is_offline(self, seconds_ago: float) -> None:
        assert presence(seconds_ago) is PresenceState.OFFLINE

    def test_the_threshold_is_the_offline_boundary(self) -> None:
        assert presence(THRESHOLD - 0.001) is PresenceState.STALE
        assert presence(THRESHOLD) is PresenceState.OFFLINE


class TestEdgeCases:
    def test_a_future_heartbeat_is_online_not_offline(self) -> None:
        """Device clock skew can put ``last_seen_at`` slightly ahead of the
        server.  A naive ``now - last_seen >= threshold`` on a negative age is
        fine, but a naive ``abs()`` would report a fresh device as offline.
        """
        future = NOW + timedelta(seconds=30)
        assert evaluate_presence(future, THRESHOLD, now=NOW) is PresenceState.ONLINE

    def test_naive_timestamps_are_assumed_utc(self) -> None:
        """Every timestamp written is TIMESTAMPTZ, but a value rehydrated by a
        driver that dropped tzinfo must not raise inside a read path — an
        exception here would 500 the entire fleet list.
        """
        naive = NOW.replace(tzinfo=None) - timedelta(seconds=10)
        assert evaluate_presence(naive, THRESHOLD, now=NOW) is PresenceState.ONLINE

    def test_a_zero_threshold_makes_everything_offline(self) -> None:
        """Degenerate but valid config; it must not divide by zero or loop."""
        assert evaluate_presence(NOW, 0, now=NOW) is PresenceState.OFFLINE


class TestSecondsSinceSeen:
    def test_returns_none_when_never_seen(self) -> None:
        assert seconds_since_seen(None, now=NOW) is None

    def test_returns_the_age(self) -> None:
        assert seconds_since_seen(NOW - timedelta(seconds=42), now=NOW) == 42.0

    def test_clamps_negative_ages_to_zero(self) -> None:
        """A clock-skewed device should read as "just seen", not "seen in -30
        seconds", which would render as nonsense in the UI.
        """
        assert seconds_since_seen(NOW + timedelta(seconds=30), now=NOW) == 0.0


class TestThresholdRationale:
    def test_sixty_seconds_covers_thirty_missed_two_second_heartbeats(self) -> None:
        """Documents the choice as an executable assertion.

        Devices publish every ~2 s, so the default 60 s window tolerates ~30
        consecutive misses — comfortably past a dropped packet, an MQTT
        reconnect, or an API redeploy, which is what prevents marker flicker.
        """
        publish_interval = 2.0
        assert THRESHOLD / publish_interval == 30.0
        # One missed heartbeat must never read as offline.
        assert presence(publish_interval * 2) is PresenceState.ONLINE
