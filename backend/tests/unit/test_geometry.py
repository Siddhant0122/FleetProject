"""Geodesy: distances, point-to-polyline, bounding boxes.

Route-deviation alerting is only as trustworthy as this arithmetic, so the
assertions use independently-known reference values rather than the code's own
output.
"""

from __future__ import annotations

import math

import pytest

from app.domain.routes.geometry import (
    BoundingBox,
    InvalidCoordinateError,
    RouteGeometry,
    distance_point_to_segment_meters,
    haversine_meters,
    validate_coordinate,
)


class TestHaversine:
    def test_zero_distance(self) -> None:
        assert haversine_meters((77.5946, 12.9716), (77.5946, 12.9716)) == 0.0

    def test_one_degree_of_latitude_is_about_111_km(self) -> None:
        """A degree of latitude is ~111.2 km everywhere — a value that can be
        checked without trusting this implementation.
        """
        distance = haversine_meters((0.0, 0.0), (0.0, 1.0))
        assert 111_000 < distance < 111_400

    def test_longitude_degree_shrinks_with_latitude(self) -> None:
        """cos(lat) scaling.  Getting this wrong is the classic bug that makes
        deviation detection silently looser away from the equator.
        """
        at_equator = haversine_meters((0.0, 0.0), (1.0, 0.0))
        at_sixty = haversine_meters((0.0, 60.0), (1.0, 60.0))
        # cos(60°) = 0.5 exactly.
        assert at_sixty == pytest.approx(at_equator * 0.5, rel=0.01)

    def test_known_city_pair(self) -> None:
        """Bengaluru to Mumbai is ~845 km great-circle."""
        bengaluru = (77.5946, 12.9716)
        mumbai = (72.8777, 19.0760)
        assert haversine_meters(bengaluru, mumbai) == pytest.approx(845_000, rel=0.02)

    def test_is_symmetric(self) -> None:
        a, b = (10.0, 20.0), (30.0, 40.0)
        assert haversine_meters(a, b) == pytest.approx(haversine_meters(b, a))


class TestPointToSegment:
    def test_point_on_the_segment_is_zero(self) -> None:
        distance = distance_point_to_segment_meters(
            (0.5, 0.0), (0.0, 0.0), (1.0, 0.0)
        )
        assert distance < 1.0

    def test_perpendicular_distance(self) -> None:
        """A point 0.001° north of an east-west segment is ~111 m from it."""
        distance = distance_point_to_segment_meters(
            (0.5, 0.001), (0.0, 0.0), (1.0, 0.0)
        )
        assert distance == pytest.approx(111.2, rel=0.02)

    def test_clamps_beyond_the_start(self) -> None:
        """Without endpoint clamping this would measure to the infinite line and
        return ~0, letting a vehicle driving away from the route's start read as
        on-route.
        """
        # 1 degree of longitude west of the segment start, at the equator.
        distance = distance_point_to_segment_meters(
            (-1.0, 0.0), (0.0, 0.0), (1.0, 0.0)
        )
        assert distance == pytest.approx(111_320, rel=0.02)

    def test_clamps_beyond_the_end(self) -> None:
        distance = distance_point_to_segment_meters(
            (2.0, 0.0), (0.0, 0.0), (1.0, 0.0)
        )
        assert distance == pytest.approx(111_320, rel=0.02)

    def test_degenerate_segment_falls_back_to_point_distance(self) -> None:
        """Duplicated vertices are common in exported KML; a zero-length segment
        must not divide by zero.
        """
        distance = distance_point_to_segment_meters(
            (0.0, 0.001), (0.0, 0.0), (0.0, 0.0)
        )
        assert distance == pytest.approx(111.2, rel=0.02)
        assert math.isfinite(distance)


class TestCoordinateValidation:
    @pytest.mark.parametrize(
        ("lon", "lat"),
        [(0.0, 0.0), (180.0, 90.0), (-180.0, -90.0), (77.5946, 12.9716)],
    )
    def test_accepts_valid(self, lon: float, lat: float) -> None:
        assert validate_coordinate(lon, lat) == (lon, lat)

    @pytest.mark.parametrize(
        ("lon", "lat"),
        [
            (181.0, 0.0),
            (-181.0, 0.0),
            (0.0, 91.0),
            (0.0, -91.0),
            # The classic transposed-coordinate bug: a valid latitude used as a
            # longitude is often still in range, but a valid longitude used as a
            # latitude usually is not — which is what catches it.
            (0.0, 120.0),
        ],
    )
    def test_rejects_out_of_range(self, lon: float, lat: float) -> None:
        with pytest.raises(InvalidCoordinateError):
            validate_coordinate(lon, lat)


class TestRouteGeometry:
    def test_requires_two_distinct_points(self) -> None:
        with pytest.raises(ValueError):
            RouteGeometry.from_points([(0.0, 0.0)])
        with pytest.raises(ValueError):
            # Same point repeated collapses to one, which is not a route.
            RouteGeometry.from_points([(0.0, 0.0), (0.0, 0.0), (0.0, 0.0)])

    def test_collapses_consecutive_duplicates(self) -> None:
        geometry = RouteGeometry.from_points(
            [(0.0, 0.0), (0.0, 0.0), (1.0, 0.0), (1.0, 0.0), (2.0, 0.0)]
        )
        assert len(geometry.points) == 3

    def test_keeps_non_consecutive_repeats(self) -> None:
        """A route that returns to a previous point (a loop) is legitimate; only
        *consecutive* duplicates are noise.
        """
        geometry = RouteGeometry.from_points(
            [(0.0, 0.0), (1.0, 0.0), (0.0, 0.0)]
        )
        assert len(geometry.points) == 3

    def test_total_length_sums_segments(self) -> None:
        geometry = RouteGeometry.from_points([(0.0, 0.0), (1.0, 0.0), (2.0, 0.0)])
        one_degree = haversine_meters((0.0, 0.0), (1.0, 0.0))
        assert geometry.total_length_meters == pytest.approx(2 * one_degree, rel=1e-6)

    def test_distance_to_route_picks_the_nearest_segment(self) -> None:
        # An L-shaped route.
        geometry = RouteGeometry.from_points(
            [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0)]
        )
        # Just north of the midpoint of the first (east-west) leg.
        assert geometry.distance_to_route_meters((0.5, 0.001)) == pytest.approx(
            111.2, rel=0.05
        )
        # Just east of the midpoint of the second (north-south) leg.
        assert geometry.distance_to_route_meters((1.001, 0.5)) == pytest.approx(
            111.2, rel=0.05
        )

    def test_point_on_route_is_effectively_zero(self) -> None:
        geometry = RouteGeometry.from_points([(0.0, 0.0), (1.0, 0.0)])
        assert geometry.distance_to_route_meters((0.5, 0.0)) < 1.0

    def test_round_trip_through_storage(self) -> None:
        """The JSONB representation must survive a round trip exactly, or stored
        routes would drift from uploaded ones.
        """
        original = RouteGeometry.from_points([(1.5, 2.5), (3.5, 4.5), (5.5, 6.5)])
        restored = RouteGeometry.from_stored(original.to_stored())
        assert restored.points == original.points
        assert restored.total_length_meters == pytest.approx(
            original.total_length_meters
        )

    def test_simplified_preserves_endpoints(self) -> None:
        points = [(i / 100.0, 0.0) for i in range(500)]
        geometry = RouteGeometry.from_points(points)
        simplified = geometry.simplified(50)
        assert len(simplified.points) <= 50
        assert simplified.points[0] == geometry.points[0]
        assert simplified.points[-1] == geometry.points[-1]

    def test_simplified_is_a_noop_when_already_small(self) -> None:
        geometry = RouteGeometry.from_points([(0.0, 0.0), (1.0, 1.0)])
        assert geometry.simplified(100) is geometry


class TestBoundingBox:
    def test_from_points(self) -> None:
        box = BoundingBox.from_points([(1.0, 2.0), (3.0, -4.0), (-5.0, 6.0)])
        assert (box.min_lon, box.max_lon) == (-5.0, 3.0)
        assert (box.min_lat, box.max_lat) == (-4.0, 6.0)

    def test_contains(self) -> None:
        box = BoundingBox(0.0, 0.0, 10.0, 10.0)
        assert box.contains((5.0, 5.0))
        assert box.contains((0.0, 0.0))  # inclusive
        assert not box.contains((11.0, 5.0))

    def test_expansion_grows_the_box(self) -> None:
        box = BoundingBox(0.0, 0.0, 1.0, 1.0)
        expanded = box.expanded_by_meters(1000.0)
        assert expanded.min_lon < box.min_lon
        assert expanded.max_lat > box.max_lat
        # 1 km is ~0.009° of latitude.
        assert expanded.max_lat - box.max_lat == pytest.approx(0.009, abs=0.001)

    def test_expansion_survives_the_pole(self) -> None:
        """cos(lat) -> 0 at the poles; without a guard this divides by zero."""
        box = BoundingBox(0.0, 89.9, 1.0, 90.0)
        expanded = box.expanded_by_meters(1000.0)
        assert math.isfinite(expanded.min_lon)
        assert math.isfinite(expanded.max_lon)

    def test_empty_points_rejected(self) -> None:
        with pytest.raises(ValueError):
            BoundingBox.from_points([])
