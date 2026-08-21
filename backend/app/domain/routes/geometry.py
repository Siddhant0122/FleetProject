"""Geodesy for route-deviation detection.

Why plain Python instead of PostGIS
-----------------------------------
The only geometric question this product asks is *"how far is this point from
this polyline?"*, evaluated once per telemetry message on a route of a few
thousand vertices.  That is a handful of microseconds of arithmetic.  PostGIS
would add an extension dependency, a second geometry type system, a migration
that many managed Postgres tiers gate behind a flag, and a network round-trip
per reading — to answer a question we can answer exactly here.

Routes are stored as JSONB coordinate arrays.  The upgrade path is real and
cheap if it is ever needed: add a ``geography(LINESTRING)`` column populated
from the same JSONB, and replace the body of
``distance_to_route_meters`` with ``ST_Distance``.  Nothing else changes,
because callers depend on this function, not on how it computes.

Accuracy: distances are computed with the haversine formula on a spherical
Earth (R = 6371008.8 m, the WGS-84 mean radius).  Worst-case error versus a
proper ellipsoidal (Vincenty/Karney) computation is ~0.5%.  Against a deviation
threshold of 150 m that is sub-metre — far below GPS noise, which is the real
error term.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable, Sequence

EARTH_RADIUS_M: float = 6_371_008.8

#: ``(longitude, latitude)`` — GeoJSON/KML order, kept consistently everywhere
#: geometry is stored or passed around.  API payloads use named fields
#: (``latitude``/``longitude``) so no caller has to remember the order.
Coordinate = tuple[float, float]


class InvalidCoordinateError(ValueError):
    """A coordinate outside the valid WGS-84 range."""


def validate_coordinate(longitude: float, latitude: float) -> Coordinate:
    if not (-180.0 <= longitude <= 180.0):
        raise InvalidCoordinateError(f"longitude {longitude} outside [-180, 180]")
    if not (-90.0 <= latitude <= 90.0):
        raise InvalidCoordinateError(f"latitude {latitude} outside [-90, 90]")
    return (longitude, latitude)


def haversine_meters(a: Coordinate, b: Coordinate) -> float:
    """Great-circle distance between two ``(lon, lat)`` points, in metres."""
    lon1, lat1 = a
    lon2, lat2 = b
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi = phi2 - phi1
    d_lambda = math.radians(lon2 - lon1)
    h = (
        math.sin(d_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2.0) ** 2
    )
    return 2.0 * EARTH_RADIUS_M * math.asin(math.sqrt(min(1.0, h)))


def _project_to_local_meters(
    point: Coordinate, origin_lat_rad: float
) -> tuple[float, float]:
    """Equirectangular projection to local metres around ``origin_lat_rad``.

    Segment-distance needs planar geometry.  Over a single route segment (tens
    to hundreds of metres) the local tangent plane is an excellent
    approximation, and the ``cos(lat)`` term keeps longitude correctly scaled —
    without it, deviation detection would silently loosen toward the poles.
    """
    lon, lat = point
    x = math.radians(lon) * math.cos(origin_lat_rad) * EARTH_RADIUS_M
    y = math.radians(lat) * EARTH_RADIUS_M
    return x, y


def distance_point_to_segment_meters(
    point: Coordinate, seg_start: Coordinate, seg_end: Coordinate
) -> float:
    """Perpendicular distance from ``point`` to the segment, clamped to endpoints.

    Clamping matters: without it a vehicle sitting at the start of a route would
    be measured against the *infinite line* through the first segment and could
    read as on-route while driving away perpendicular to the route's beginning.
    """
    origin_lat_rad = math.radians(point[1])
    px, py = _project_to_local_meters(point, origin_lat_rad)
    ax, ay = _project_to_local_meters(seg_start, origin_lat_rad)
    bx, by = _project_to_local_meters(seg_end, origin_lat_rad)

    abx, aby = bx - ax, by - ay
    seg_len_sq = abx * abx + aby * aby
    if seg_len_sq == 0.0:  # degenerate segment (duplicated vertex)
        return math.hypot(px - ax, py - ay)

    t = ((px - ax) * abx + (py - ay) * aby) / seg_len_sq
    t = max(0.0, min(1.0, t))  # clamp onto the segment
    cx, cy = ax + t * abx, ay + t * aby
    return math.hypot(px - cx, py - cy)


@dataclass(frozen=True, slots=True)
class BoundingBox:
    min_lon: float
    min_lat: float
    max_lon: float
    max_lat: float

    @classmethod
    def from_points(cls, points: Sequence[Coordinate]) -> "BoundingBox":
        if not points:
            raise ValueError("cannot compute a bounding box of zero points")
        lons = [p[0] for p in points]
        lats = [p[1] for p in points]
        return cls(min(lons), min(lats), max(lons), max(lats))

    def to_dict(self) -> dict[str, float]:
        return {
            "min_lon": self.min_lon,
            "min_lat": self.min_lat,
            "max_lon": self.max_lon,
            "max_lat": self.max_lat,
        }

    def expanded_by_meters(self, meters: float) -> "BoundingBox":
        d_lat = math.degrees(meters / EARTH_RADIUS_M)
        mid_lat = math.radians((self.min_lat + self.max_lat) / 2.0)
        # Guard the pole singularity where cos(lat) -> 0.
        cos_lat = max(math.cos(mid_lat), 1e-6)
        d_lon = math.degrees(meters / (EARTH_RADIUS_M * cos_lat))
        return BoundingBox(
            self.min_lon - d_lon,
            self.min_lat - d_lat,
            self.max_lon + d_lon,
            self.max_lat + d_lat,
        )

    def contains(self, point: Coordinate) -> bool:
        lon, lat = point
        return (
            self.min_lon <= lon <= self.max_lon and self.min_lat <= lat <= self.max_lat
        )


@dataclass(frozen=True, slots=True)
class RouteGeometry:
    """An immutable, validated polyline — the in-memory form of a planned route.

    Built once per route (by ``KmlRouteParser``) or rehydrated from JSONB, then
    reused for every telemetry point of every trip on that route.
    """

    points: tuple[Coordinate, ...]
    total_length_meters: float
    bounding_box: BoundingBox

    @classmethod
    def from_points(cls, points: Iterable[Coordinate]) -> "RouteGeometry":
        cleaned: list[Coordinate] = []
        for lon, lat in points:
            coordinate = validate_coordinate(float(lon), float(lat))
            # Collapse consecutive duplicates: KML exports are full of them and
            # they only add work to the distance loop.
            if not cleaned or cleaned[-1] != coordinate:
                cleaned.append(coordinate)
        if len(cleaned) < 2:
            raise ValueError("a route needs at least 2 distinct points")

        length = sum(
            haversine_meters(cleaned[i], cleaned[i + 1])
            for i in range(len(cleaned) - 1)
        )
        return cls(
            points=tuple(cleaned),
            total_length_meters=length,
            bounding_box=BoundingBox.from_points(cleaned),
        )

    @classmethod
    def from_stored(cls, raw: Sequence[Sequence[float]]) -> "RouteGeometry":
        """Rehydrate from the JSONB ``[[lon, lat], ...]`` representation."""
        return cls.from_points((float(p[0]), float(p[1])) for p in raw)

    def to_stored(self) -> list[list[float]]:
        return [[lon, lat] for lon, lat in self.points]

    def distance_to_route_meters(self, point: Coordinate) -> float:
        """Shortest distance from ``point`` to any segment of the route.

        O(number of segments).  A route of 20 000 points (the configured cap)
        is ~2 ms in CPython — acceptable at the telemetry rates this system
        targets.  If routes or message rates grow an order of magnitude, the fix
        is a spatial index over segments or a "search near the last matched
        segment index" optimisation, both of which fit behind this signature.
        """
        best = math.inf
        for i in range(len(self.points) - 1):
            d = distance_point_to_segment_meters(
                point, self.points[i], self.points[i + 1]
            )
            if d < best:
                best = d
                if best == 0.0:
                    break
        return best

    def simplified(self, max_points: int) -> "RouteGeometry":
        """Uniformly decimated copy, used to keep API/map payloads small.

        Endpoints are always preserved so the simplified line still starts and
        ends where the route does.
        """
        if max_points < 2 or len(self.points) <= max_points:
            return self
        step = len(self.points) / (max_points - 1)
        indices = sorted({int(i * step) for i in range(max_points - 1)} | {len(self.points) - 1})
        return RouteGeometry.from_points(self.points[i] for i in indices)
