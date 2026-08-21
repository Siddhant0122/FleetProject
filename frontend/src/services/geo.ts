import type { LatLngBoundsExpression, LatLngTuple } from 'leaflet';
import type { RouteBoundingBox, RouteCoordinate, TripTrackPoint } from '../types/api';

/** Anything with a lat/lon can be turned into a Leaflet tuple. */
export interface GeoPointLike {
  latitude: number;
  longitude: number;
}

export function toLatLng(point: GeoPointLike): LatLngTuple {
  return [point.latitude, point.longitude];
}

export function toLatLngs(points: readonly GeoPointLike[]): LatLngTuple[] {
  return points.map(toLatLng);
}

/**
 * Leaflet throws if handed empty or non-finite bounds, and a fitBounds on a
 * single point zooms to maximum. Both cases return null so callers can fall
 * back to a default view instead of crashing the map.
 */
export function boundsOf(points: readonly GeoPointLike[]): LatLngBoundsExpression | null {
  const valid = points.filter(
    (p) => Number.isFinite(p.latitude) && Number.isFinite(p.longitude),
  );
  if (valid.length === 0) return null;

  let minLat = Number.POSITIVE_INFINITY;
  let minLon = Number.POSITIVE_INFINITY;
  let maxLat = Number.NEGATIVE_INFINITY;
  let maxLon = Number.NEGATIVE_INFINITY;

  for (const point of valid) {
    minLat = Math.min(minLat, point.latitude);
    minLon = Math.min(minLon, point.longitude);
    maxLat = Math.max(maxLat, point.latitude);
    maxLon = Math.max(maxLon, point.longitude);
  }

  return [
    [minLat, minLon],
    [maxLat, maxLon],
  ];
}

export function bboxToBounds(bbox: RouteBoundingBox): LatLngBoundsExpression {
  return [
    [bbox.min_lat, bbox.min_lon],
    [bbox.max_lat, bbox.max_lon],
  ];
}

/**
 * Splits a track into runs of consecutive points that share the same on/off
 * route verdict, so each run can be drawn as its own coloured polyline.
 *
 * The boundary point is duplicated into both runs on purpose -- without it the
 * rendered line has a visible gap at every transition.
 */
export interface TrackSegment {
  points: LatLngTuple[];
  offRoute: boolean;
}

export function segmentTrackByDeviation(
  points: readonly TripTrackPoint[],
  thresholdMeters: number,
): TrackSegment[] {
  if (points.length === 0) return [];

  const isOff = (point: TripTrackPoint): boolean =>
    point.route_distance_meters !== null && point.route_distance_meters > thresholdMeters;

  const segments: TrackSegment[] = [];
  let current: TrackSegment = { points: [], offRoute: isOff(points[0]!) };

  for (const point of points) {
    const off = isOff(point);
    if (off !== current.offRoute && current.points.length > 0) {
      const lastPoint = current.points[current.points.length - 1]!;
      segments.push(current);
      current = { points: [lastPoint], offRoute: off };
    }
    current.points.push(toLatLng(point));
  }

  if (current.points.length > 0) segments.push(current);
  return segments;
}

export function routeCoordinatesToLatLngs(
  coordinates: readonly RouteCoordinate[],
): LatLngTuple[] {
  return coordinates.map((c) => [c.latitude, c.longitude]);
}

/** Great-circle distance in metres. Used only for client-side display. */
export function haversineMeters(a: GeoPointLike, b: GeoPointLike): number {
  const EARTH_RADIUS_M = 6_371_000;
  const toRad = (deg: number): number => (deg * Math.PI) / 180;

  const dLat = toRad(b.latitude - a.latitude);
  const dLon = toRad(b.longitude - a.longitude);
  const lat1 = toRad(a.latitude);
  const lat2 = toRad(b.latitude);

  const h =
    Math.sin(dLat / 2) ** 2 +
    Math.cos(lat1) * Math.cos(lat2) * Math.sin(dLon / 2) ** 2;

  return 2 * EARTH_RADIUS_M * Math.asin(Math.min(1, Math.sqrt(h)));
}
