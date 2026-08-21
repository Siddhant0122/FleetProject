"""Device simulator: three or more vehicles publishing telemetry over MQTT.

What it is pretending to be
---------------------------
A fleet of IoT trackers.  Each simulated device drives its assigned planned
route, samples "sensors", and publishes to
``<prefix>/telemetry/<vehicle_uuid>``.  It is the same input path a real device
would use — the backend cannot tell the difference, which is the point: the
ingestion pipeline is exercised for real, not through a test hook.

The trip gate
-------------
The brief requires that nothing meaningful is published outside a trip.  The
simulator honours that by asking the API which of its vehicles have a running
trip, and publishing only for those.  Two consequences worth stating:

* The *authoritative* gate is still server-side — ``TelemetryService`` refuses to
  persist a reading with no RUNNING trip, and ``telemetry_readings.trip_id`` is
  NOT NULL, so even a misbehaving device cannot write outside a trip.  The
  simulator's check is politeness, not security.
* It polls rather than being pushed to.  A real deployment would push commands
  down an MQTT topic (``<prefix>/commands/<vehicle_id>``, already defined in
  config) to avoid the poll.  Polling is used here because it needs no
  server-side command publisher for a dev tool, and the interval (5 s) is
  irrelevant next to the trip lengths involved.  This is a deliberate
  simplification, flagged rather than hidden.

Sensor synthesis
----------------
Values are physically coherent rather than random, because incoherent data would
be *rejected* by ``domain/telemetry/reading.py`` and the demo would silently show
nothing:

* temperature follows a diurnal cycle and drops with elevation (~6.5 °C/km, the
  standard atmospheric lapse rate);
* humidity does a slow random walk within bounds;
* dew point is **derived** from temperature and humidity with the Magnus
  formula, which guarantees ``dew_point <= temperature`` — the cross-field check
  the validator enforces;
* elevation is interpolated along the route with gentle noise.

Usage
-----
    python -m simulator.vehicle_simulator --auto-trip
    python -m simulator.vehicle_simulator --deviate NW-TRK-001
    python -m simulator.vehicle_simulator --interval 1 --speed 3
"""

from __future__ import annotations

import argparse
import json
import math
import random
import signal
import ssl
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import paho.mqtt.client as mqtt

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import get_settings  # noqa: E402

EARTH_RADIUS_M = 6_371_008.8

#: Used when composing multi-line diagnostics.
NEWLINE = chr(10)


# --------------------------------------------------------------------------- #
# Sensor synthesis
# --------------------------------------------------------------------------- #
def dew_point_celsius(temperature_c: float, humidity_pct: float) -> float:
    """Magnus-Tetens approximation.

    Used rather than "temperature minus a random number" because the backend
    rejects a dew point above the air temperature (a real physical
    impossibility), and a naive generator trips that check regularly.
    """
    humidity = max(1.0, min(100.0, humidity_pct))
    gamma = math.log(humidity / 100.0) + (17.625 * temperature_c) / (
        243.04 + temperature_c
    )
    return round((243.04 * gamma) / (17.625 - gamma), 2)


def _interpolate(a: tuple[float, float], b: tuple[float, float], t: float) -> tuple[float, float]:
    """Linear interpolation between two ``(lon, lat)`` points.

    Linear in degrees is wrong on a sphere, but over a route segment of tens to
    hundreds of metres the error is centimetres — far below GPS noise, and this
    is a simulator.
    """
    return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)


def _offset_meters(
    point: tuple[float, float], east_m: float, north_m: float
) -> tuple[float, float]:
    """Shift a ``(lon, lat)`` point by a metre offset.  Used to force deviation."""
    lon, lat = point
    d_lat = math.degrees(north_m / EARTH_RADIUS_M)
    cos_lat = max(math.cos(math.radians(lat)), 1e-6)
    d_lon = math.degrees(east_m / (EARTH_RADIUS_M * cos_lat))
    return (lon + d_lon, lat + d_lat)


# --------------------------------------------------------------------------- #
@dataclass
class SimulatedVehicle:
    vehicle_id: uuid.UUID
    device_code: str
    name: str
    route: list[tuple[float, float]]

    #: Index of the route segment currently being traversed.
    segment: int = 0
    #: Progress along the current segment, 0..1.
    progress: float = 0.0
    #: Set by --deviate: metres of lateral offset to apply, ramping up.
    deviation_meters: float = 0.0
    _deviation_ramp: float = 0.0

    base_elevation_m: float = 180.0
    humidity_pct: float = 55.0
    active_trip: bool = False
    published: int = 0
    _reverse: bool = False

    #: The topic the SERVER says this vehicle publishes to, taken from the
    #: vehicles API. Using it instead of rebuilding the topic locally means a
    #: prefix mismatch between backend and device is impossible -- which is a
    #: silent failure otherwise: everything looks healthy and no telemetry is
    #: ever received, because the two sides subscribed and published to
    #: different namespaces.
    telemetry_topic: str | None = None

    #: Distinct per-vehicle sensor bias, so three trucks do not report identical
    #: temperatures to two decimal places — which looks obviously fake on a chart.
    temperature_bias: float = field(default_factory=lambda: random.uniform(-1.5, 1.5))

    def advance(self, metres: float) -> None:
        """Move along the route, reversing at the ends so the demo never stops."""
        if len(self.route) < 2:
            return
        remaining = metres
        while remaining > 0:
            nxt = self.segment + (-1 if self._reverse else 1)
            if nxt < 0 or nxt >= len(self.route):
                # Bounce rather than stop: a demo fleet that parks at the end of
                # its route after ten minutes is not much of a demo.
                self._reverse = not self._reverse
                nxt = self.segment + (-1 if self._reverse else 1)
                if nxt < 0 or nxt >= len(self.route):
                    return
            a, b = self.route[self.segment], self.route[nxt]
            segment_length = max(1.0, _haversine(a, b))
            step = remaining / segment_length
            if self.progress + step < 1.0:
                self.progress += step
                return
            remaining -= (1.0 - self.progress) * segment_length
            self.segment = nxt
            self.progress = 0.0

    def current_position(self) -> tuple[float, float]:
        if len(self.route) < 2:
            return self.route[0]
        nxt = self.segment + (-1 if self._reverse else 1)
        nxt = max(0, min(len(self.route) - 1, nxt))
        point = _interpolate(self.route[self.segment], self.route[nxt], self.progress)

        # GPS noise: a few metres of jitter.  Kept well under the deviation
        # hysteresis band so it cannot by itself trip a false deviation — which
        # is exactly the property the hysteresis exists to provide, and this is
        # what demonstrates it.
        point = _offset_meters(point, random.gauss(0, 3.0), random.gauss(0, 3.0))

        if self.deviation_meters > 0:
            # Ramp in gradually so the dashboard shows a vehicle drifting off
            # route rather than teleporting, and so the ON_ROUTE -> DEVIATED
            # edge is crossed once, visibly.
            self._deviation_ramp = min(
                self.deviation_meters, self._deviation_ramp + 12.0
            )
            point = _offset_meters(point, self._deviation_ramp, self._deviation_ramp / 2)
        return point

    def sample(self, now: datetime) -> dict[str, Any]:
        lon, lat = self.current_position()

        # Elevation: route-position dependent, with slow drift.
        elevation = (
            self.base_elevation_m
            + 40.0 * math.sin(self.segment / 3.0 + self.progress)
            + random.gauss(0, 1.5)
        )

        # Diurnal temperature curve peaking mid-afternoon, minus the lapse rate.
        hour = now.hour + now.minute / 60.0
        diurnal = 24.0 + 7.0 * math.sin((hour - 9.0) / 24.0 * 2 * math.pi)
        temperature = (
            diurnal
            - (elevation / 1000.0) * 6.5  # standard atmospheric lapse rate
            + self.temperature_bias
            + random.gauss(0, 0.3)
        )

        # Humidity random-walks and is clamped; without clamping it drifts out of
        # [0, 100] within minutes and the backend rejects every reading.
        self.humidity_pct = max(
            18.0, min(97.0, self.humidity_pct + random.gauss(0, 1.2))
        )

        return {
            # A UUID per message is what makes ingestion idempotent: the backend
            # inserts ON CONFLICT (trip_id, message_id) DO NOTHING, so an MQTT
            # QoS-1 redelivery is stored exactly once.  A device that omits this
            # loses that guarantee.
            "message_id": str(uuid.uuid4()),
            "vehicle_id": str(self.vehicle_id),
            "latitude": round(lat, 6),
            "longitude": round(lon, 6),
            "temperature": round(temperature, 2),
            "humidity": round(self.humidity_pct, 2),
            "dew_point": dew_point_celsius(temperature, self.humidity_pct),
            "elevation": round(elevation, 2),
            "timestamp": now.isoformat(),
        }


def _haversine(a: tuple[float, float], b: tuple[float, float]) -> float:
    lon1, lat1 = a
    lon2, lat2 = b
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    h = (
        math.sin((phi2 - phi1) / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    )
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(min(1.0, h)))


# --------------------------------------------------------------------------- #
class FleetSimulator:
    def __init__(
        self,
        *,
        api_base_url: str,
        email: str,
        password: str,
        interval_seconds: float,
        speed_multiplier: float,
        auto_trip: bool,
        deviate: set[str],
    ) -> None:
        self._settings = get_settings()
        self._api = api_base_url.rstrip("/")
        self._email = email
        self._password = password
        self._interval = interval_seconds
        self._speed = speed_multiplier
        self._auto_trip = auto_trip
        self._deviate = deviate

        self._client = httpx.Client(timeout=15.0)
        self._token: str | None = None
        self._vehicles: dict[uuid.UUID, SimulatedVehicle] = {}
        self._mqtt: mqtt.Client | None = None
        self._running = True
        self._last_state_poll = 0.0

    # ---- API ---------------------------------------------------------- #
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"}

    def login(self) -> None:
        response = self._client.post(
            f"{self._api}/api/v1/auth/login",
            json={"email": self._email, "password": self._password},
        )
        if response.status_code != 200:
            raise SystemExit(
                f"login failed ({response.status_code}): {response.text[:300]}"
            )
        payload = response.json()
        self._token = payload["access_token"]
        user = payload["user"]
        print(
            f"[api] authenticated as {user['email']} "
            f"(role={user['role']}, org={user['organization_id']})"
        )

    def load_fleet(self) -> None:
        """Discover vehicles and their routes through the API.

        Deliberately not by reading the database: the simulator is an external
        device, and making it a database client would let it drift from what a
        real device can actually see.
        """
        vehicles = self._client.get(
            f"{self._api}/api/v1/vehicles?limit=200", headers=self._headers()
        )
        vehicles.raise_for_status()
        routes_response = self._client.get(
            f"{self._api}/api/v1/routes?limit=200", headers=self._headers()
        )
        routes_response.raise_for_status()
        route_summaries = routes_response.json()["items"]

        if not route_summaries:
            raise SystemExit(
                "no planned routes found for this organization; run "
                "`python -m scripts.seed` first"
            )

        # Fetch full geometry for each route (the list endpoint omits it on
        # purpose -- see api/routes/routes.py).
        geometries: list[tuple[str, list[tuple[float, float]]]] = []
        for summary in route_summaries:
            detail = self._client.get(
                f"{self._api}/api/v1/routes/{summary['id']}?max_points=500",
                headers=self._headers(),
            )
            detail.raise_for_status()
            coordinates = [
                (c["longitude"], c["latitude"]) for c in detail.json()["coordinates"]
            ]
            if len(coordinates) >= 2:
                geometries.append((summary["id"], coordinates))

        items = vehicles.json()["items"]
        if not items:
            raise SystemExit("no vehicles found for this organization")

        for index, item in enumerate(items):
            route_id, coordinates = geometries[index % len(geometries)]
            vehicle = SimulatedVehicle(
                vehicle_id=uuid.UUID(item["id"]),
                device_code=item["device_code"],
                name=item["name"],
                route=coordinates,
                base_elevation_m=random.uniform(80.0, 420.0),
                humidity_pct=random.uniform(40.0, 70.0),
                active_trip=item.get("active_trip_id") is not None,
                telemetry_topic=item.get("telemetry_topic"),
            )
            if vehicle.device_code in self._deviate:
                # Comfortably past the default 150 m threshold so the demo
                # actually triggers, without being absurd.
                vehicle.deviation_meters = 400.0
                print(f"[sim] {vehicle.device_code} will drift 400 m off route")
            vehicle._planned_route_id = route_id  # type: ignore[attr-defined]
            self._vehicles[vehicle.vehicle_id] = vehicle
            print(
                f"[sim] {vehicle.device_code:<12} {vehicle.name:<24} "
                f"route={len(coordinates)} pts  active_trip="
                f"{'yes' if vehicle.active_trip else 'no'}"
            )
            if vehicle.telemetry_topic:
                local = self._settings.mqtt_telemetry_topic(str(vehicle.vehicle_id))
                if vehicle.telemetry_topic != local:
                    # Not fatal (the server topic wins) but worth surfacing:
                    # it means the local MQTT_TOPIC_PREFIX disagrees with the
                    # deployment, so anything else derived from it is wrong.
                    print(f"[sim]   server topic: {vehicle.telemetry_topic}")
                    print(f"[sim]   local would be: {local}")

    def start_trips(self) -> None:
        """Start a trip for every idle vehicle (``--auto-trip``).

        A 409 ``duplicate_active_trip`` is treated as success: it means the
        vehicle is already running, which is the state we wanted. That is the
        idempotency guarantee being relied on rather than worked around.
        """
        for vehicle in self._vehicles.values():
            if vehicle.active_trip:
                continue
            route_id = getattr(vehicle, "_planned_route_id", None)
            response = self._client.post(
                f"{self._api}/api/v1/vehicles/{vehicle.vehicle_id}/trips/start",
                headers={
                    **self._headers(),
                    # Same key across restarts of this loop for this vehicle, so
                    # a retried start returns the original trip instead of a 409
                    # the caller has to interpret.
                    "Idempotency-Key": f"sim-start-{vehicle.vehicle_id}",
                },
                json={
                    "planned_route_id": route_id,
                    "notes": "started by the device simulator",
                },
            )
            if response.status_code in (200, 201):
                vehicle.active_trip = True
                print(f"[api] trip started for {vehicle.device_code}")
            elif response.status_code == 409:
                vehicle.active_trip = True
                print(f"[api] {vehicle.device_code} already on a trip")
            else:
                print(
                    f"[api] could not start trip for {vehicle.device_code}: "
                    f"{response.status_code} {response.text[:200]}"
                )

    def refresh_trip_state(self) -> None:
        """Re-read which vehicles are on a trip.

        This is the client-side half of the trip gate. It also picks up trips
        started or stopped from the dashboard, so a reviewer can press Stop and
        watch the simulator go quiet.
        """
        try:
            response = self._client.get(
                f"{self._api}/api/v1/vehicles?limit=200", headers=self._headers()
            )
            if response.status_code == 401:
                # Token expired mid-run (default TTL 60 min). Re-login rather
                # than dying, so a long demo does not need babysitting.
                print("[api] token expired; re-authenticating")
                self.login()
                return
            response.raise_for_status()
        except httpx.HTTPError as exc:
            print(f"[api] trip-state poll failed ({exc}); keeping current state")
            return

        for item in response.json()["items"]:
            vehicle = self._vehicles.get(uuid.UUID(item["id"]))
            if vehicle is None:
                continue
            now_active = item.get("active_trip_id") is not None
            if now_active != vehicle.active_trip:
                print(
                    f"[sim] {vehicle.device_code} trip "
                    f"{'started' if now_active else 'stopped'} - "
                    f"{'publishing' if now_active else 'going quiet'}"
                )
            vehicle.active_trip = now_active

    # ---- MQTT --------------------------------------------------------- #
    def connect_mqtt(self) -> None:
        client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"fleet-simulator-{uuid.uuid4().hex[:12]}",
            protocol=mqtt.MQTTv5,
        )
        if self._settings.MQTT_USERNAME:
            client.username_pw_set(
                self._settings.MQTT_USERNAME, self._settings.MQTT_PASSWORD or None
            )

        # TLS, mirroring workers/mqtt_consumer.py. This was missing originally,
        # which meant the simulator could not reach any broker that requires
        # TLS -- HiveMQ Cloud and EMQX Cloud both mandate it on 8883, so the
        # connect failed with a bare timeout and no hint that the transport was
        # the problem.
        #
        # ca_certs is left unset on purpose: paho then loads the system trust
        # store, which already contains the public CAs these brokers use.
        # Bundling a CA file would mean shipping a certificate that expires.
        if self._settings.MQTT_TLS_ENABLED:
            client.tls_set(
                cert_reqs=ssl.CERT_REQUIRED, tls_version=ssl.PROTOCOL_TLS_CLIENT
            )

        client.reconnect_delay_set(min_delay=1, max_delay=30)

        try:
            client.connect(self._settings.MQTT_BROKER, self._settings.MQTT_PORT, 60)
        except Exception as exc:
            # Fail with something actionable. The three things that actually go
            # wrong here are a missing TLS flag, missing credentials and a
            # blocked port, and a raw socket error names none of them.
            hint = [
                f"[mqtt] could not connect to {self._settings.MQTT_BROKER}:"
                f"{self._settings.MQTT_PORT} ({type(exc).__name__}: {exc})",
                f"        MQTT_TLS_ENABLED={self._settings.MQTT_TLS_ENABLED}, "
                f"username={'set' if self._settings.MQTT_USERNAME else 'EMPTY'}",
                "        Managed brokers (HiveMQ Cloud, EMQX Cloud) require TLS "
                "on port 8883 AND a username/password. Check MQTT_TLS_ENABLED, "
                "MQTT_USERNAME and MQTT_PASSWORD in .env.",
            ]
            raise SystemExit(NEWLINE.join(hint)) from exc

        client.loop_start()
        self._mqtt = client
        print(
            f"[mqtt] connecting to {self._settings.MQTT_BROKER}:"
            f"{self._settings.MQTT_PORT} "
            f"(tls={'on' if self._settings.MQTT_TLS_ENABLED else 'off'})  "
            f"prefix={self._settings.MQTT_TOPIC_PREFIX}"
        )

    def publish(self, vehicle: SimulatedVehicle, payload: dict[str, Any]) -> None:
        assert self._mqtt is not None
        # Server-provided topic first. Falling back to building it locally only
        # if the API did not supply one, which keeps this working against an
        # older backend.
        topic = vehicle.telemetry_topic or self._settings.mqtt_telemetry_topic(
            str(vehicle.vehicle_id)
        )
        # QoS 1: at-least-once.  Duplicates are safe because the backend's
        # unique index on (trip_id, message_id) makes the insert idempotent, so
        # at-least-once delivery yields exactly-once persistence.
        self._mqtt.publish(topic, json.dumps(payload), qos=self._settings.MQTT_QOS)
        vehicle.published += 1

    # ---- main loop ---------------------------------------------------- #
    def run(self) -> None:
        self.login()
        self.load_fleet()
        if self._auto_trip:
            self.start_trips()
        self.connect_mqtt()

        # Metres per tick.  ~50 km/h at the default 2 s interval.
        metres_per_tick = 13.9 * self._interval * self._speed
        print(
            f"\n[sim] running: {len(self._vehicles)} vehicles, "
            f"{self._interval}s interval, ~{metres_per_tick:.0f} m/tick. Ctrl-C to stop.\n"
        )

        tick = 0
        while self._running:
            started = time.monotonic()
            now = datetime.now(timezone.utc)

            # Re-check the gate every 5 s rather than every tick, so a 1 s
            # interval does not hammer the API.
            if started - self._last_state_poll > 5.0:
                self.refresh_trip_state()
                self._last_state_poll = started

            published = 0
            for vehicle in self._vehicles.values():
                vehicle.advance(metres_per_tick)
                if not vehicle.active_trip:
                    # The trip gate.  Nothing is published between trips.
                    continue
                self.publish(vehicle, vehicle.sample(now))
                published += 1

            tick += 1
            if tick % 15 == 0:
                total = sum(v.published for v in self._vehicles.values())
                active = sum(1 for v in self._vehicles.values() if v.active_trip)
                print(
                    f"[sim] tick {tick}: {active}/{len(self._vehicles)} on trips, "
                    f"{total} messages published"
                )
            elif published == 0 and tick % 5 == 0:
                print(
                    "[sim] no vehicle is on a trip — nothing published "
                    "(start a trip in the dashboard, or use --auto-trip)"
                )

            elapsed = time.monotonic() - started
            time.sleep(max(0.0, self._interval - elapsed))

    def stop(self) -> None:
        self._running = False

    def shutdown(self) -> None:
        if self._mqtt is not None:
            self._mqtt.loop_stop()
            self._mqtt.disconnect()
        self._client.close()
        total = sum(v.published for v in self._vehicles.values())
        print(f"\n[sim] stopped. {total} messages published.")


def main() -> None:
    settings = get_settings()
    parser = argparse.ArgumentParser(
        description="Simulate a fleet of MQTT telemetry devices."
    )
    parser.add_argument(
        "--api", default="http://localhost:8000", help="API base URL."
    )
    parser.add_argument(
        "--email",
        default="admin@northwind.example.com",
        help="Organization user to authenticate as.",
    )
    parser.add_argument(
        "--password",
        default=settings.SEED_DEMO_USER_PASSWORD,
        help="Password (defaults to SEED_DEMO_USER_PASSWORD).",
    )
    parser.add_argument(
        "--interval", type=float, default=2.0, help="Seconds between samples."
    )
    parser.add_argument(
        "--speed", type=float, default=1.0, help="Speed multiplier (1.0 ~= 50 km/h)."
    )
    parser.add_argument(
        "--auto-trip",
        action="store_true",
        help="Start a trip for every idle vehicle before publishing.",
    )
    parser.add_argument(
        "--deviate",
        action="append",
        default=[],
        metavar="DEVICE_CODE",
        help="Force this vehicle off route (repeatable) to trigger a deviation alert.",
    )
    args = parser.parse_args()

    simulator = FleetSimulator(
        api_base_url=args.api,
        email=args.email,
        password=args.password,
        interval_seconds=args.interval,
        speed_multiplier=args.speed,
        auto_trip=args.auto_trip,
        deviate=set(args.deviate),
    )

    def handle_signal(_signum: int, _frame: Any) -> None:
        print("\n[sim] shutting down…")
        simulator.stop()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    try:
        simulator.run()
    finally:
        simulator.shutdown()


if __name__ == "__main__":
    main()
