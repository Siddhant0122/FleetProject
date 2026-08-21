import { useEffect, useMemo, useRef } from 'react';
import {
  CircleMarker,
  MapContainer,
  Polyline,
  Popup,
  TileLayer,
  useMap,
} from 'react-leaflet';
import 'leaflet/dist/leaflet.css';
import { useQuery } from '@tanstack/react-query';
import { getTripTrack } from '../../api/trips';
import { getRoute } from '../../api/routes';
import Spinner from '../../components/Spinner';
import EmptyState from '../../components/EmptyState';
import {
  boundsOf,
  routeCoordinatesToLatLngs,
  segmentTrackByDeviation,
} from '../../services/geo';
import {
  MAP_FALLBACK_CENTER,
  MAP_FALLBACK_ZOOM,
  OSM_ATTRIBUTION,
  OSM_TILE_URL,
  ROUTE_MAX_POINTS,
  TRACK_MAX_POINTS,
} from '../../utils/constants';
import { errorMessage } from '../../utils/errors';
import { formatDateTime, formatDistance } from '../../services/format';
import type { LatLngTuple } from 'leaflet';

const TRAIL_COLOR = '#2563eb';
const TRAIL_OFF_ROUTE_COLOR = '#dc2626';
const PLANNED_ROUTE_COLOR = '#7c3aed';

/** One-shot fit; historical geometry does not change while you look at it. */
function FitToGeometry({ points }: { points: LatLngTuple[] }): null {
  const map = useMap();
  const hasFitted = useRef(false);

  useEffect(() => {
    if (hasFitted.current || points.length === 0) return;
    const bounds = boundsOf(
      points.map(([lat, lon]) => ({ latitude: lat, longitude: lon })),
    );
    if (!bounds) return;
    hasFitted.current = true;
    map.fitBounds(bounds, { padding: [30, 30], maxZoom: 16 });
  }, [points, map]);

  return null;
}

interface TripMapProps {
  tripId: string;
  plannedRouteId: string | null;
  /**
   * Threshold used to colour the trail. Comes from the trip's deviation
   * records, which is the only place the server states the value it actually
   * applied.
   */
  deviationThresholdMeters: number;
  height?: number;
}

export function TripMap({
  tripId,
  plannedRouteId,
  deviationThresholdMeters,
  height = 460,
}: TripMapProps): JSX.Element {
  const trackQuery = useQuery({
    queryKey: ['trips', tripId, 'track', TRACK_MAX_POINTS],
    queryFn: ({ signal }) => getTripTrack(tripId, TRACK_MAX_POINTS, signal),
  });

  const routeQuery = useQuery({
    queryKey: ['routes', plannedRouteId, 'detail', ROUTE_MAX_POINTS],
    queryFn: ({ signal }) => getRoute(plannedRouteId!, ROUTE_MAX_POINTS, signal),
    // Most trips have no planned route; skip the request entirely for those.
    enabled: plannedRouteId !== null,
  });

  const track = trackQuery.data;

  /**
   * The trail is split into on/off-route runs so deviation is visible as red
   * segments rather than something the user has to read off a number.
   */
  const segments = useMemo(
    () =>
      track ? segmentTrackByDeviation(track.points, deviationThresholdMeters) : [],
    [track, deviationThresholdMeters],
  );

  const plannedLine = useMemo(
    () => (routeQuery.data ? routeCoordinatesToLatLngs(routeQuery.data.coordinates) : []),
    [routeQuery.data],
  );

  const fitPoints = useMemo<LatLngTuple[]>(() => {
    const trackPoints: LatLngTuple[] = (track?.points ?? []).map((p) => [
      p.latitude,
      p.longitude,
    ]);
    return [...trackPoints, ...plannedLine];
  }, [track, plannedLine]);

  if (trackQuery.isPending) return <Spinner block label="Loading trip track" />;

  if (trackQuery.isError) {
    return (
      <EmptyState
        variant="error"
        title="Could not load the trip track"
        description={errorMessage(trackQuery.error)}
        onRetry={() => void trackQuery.refetch()}
      />
    );
  }

  if (!track || track.points.length === 0) {
    return (
      <EmptyState
        title="No GPS points recorded"
        description="This trip has no telemetry yet, so there is nothing to draw."
      />
    );
  }

  const firstPoint = track.points[0]!;
  const lastPoint = track.points[track.points.length - 1]!;

  return (
    <div className="trip-map">
      <div className="trip-map-legend">
        <span className="legend-item">
          <span className="legend-swatch" style={{ background: TRAIL_COLOR }} />
          Actual path
        </span>
        <span className="legend-item">
          <span className="legend-swatch" style={{ background: TRAIL_OFF_ROUTE_COLOR }} />
          Off route (&gt;{formatDistance(deviationThresholdMeters)})
        </span>
        {plannedRouteId ? (
          <span className="legend-item">
            <span className="legend-swatch" style={{ background: PLANNED_ROUTE_COLOR }} />
            Planned route
          </span>
        ) : null}
        {track.downsampled ? (
          <span className="legend-note">
            Showing {track.point_count} downsampled points
          </span>
        ) : null}
      </div>

      <div className="trip-map-canvas" style={{ height: height + 'px' }}>
        <MapContainer
          center={MAP_FALLBACK_CENTER}
          zoom={MAP_FALLBACK_ZOOM}
          scrollWheelZoom
          style={{ height: '100%', width: '100%' }}
        >
          <TileLayer url={OSM_TILE_URL} attribution={OSM_ATTRIBUTION} />
          <FitToGeometry points={fitPoints} />

          {/* Planned route first so the actual trail draws on top of it. */}
          {plannedLine.length > 1 ? (
            <Polyline
              positions={plannedLine}
              pathOptions={{
                color: PLANNED_ROUTE_COLOR,
                weight: 5,
                opacity: 0.5,
                dashArray: '8 6',
              }}
            />
          ) : null}

          {segments.map((segment, index) => (
            <Polyline
              // Index is a stable key here: segments are recomputed wholesale
              // from immutable historical data, never reordered in place.
              key={'segment-' + index}
              positions={segment.points}
              pathOptions={{
                color: segment.offRoute ? TRAIL_OFF_ROUTE_COLOR : TRAIL_COLOR,
                weight: 4,
                opacity: 0.9,
              }}
            />
          ))}

          <CircleMarker
            center={[firstPoint.latitude, firstPoint.longitude]}
            radius={7}
            pathOptions={{ color: '#ffffff', fillColor: '#16a34a', fillOpacity: 1, weight: 2 }}
          >
            <Popup>
              <strong>Start</strong>
              <br />
              {formatDateTime(firstPoint.recorded_at)}
            </Popup>
          </CircleMarker>

          <CircleMarker
            center={[lastPoint.latitude, lastPoint.longitude]}
            radius={7}
            pathOptions={{ color: '#ffffff', fillColor: '#111827', fillOpacity: 1, weight: 2 }}
          >
            <Popup>
              <strong>Latest</strong>
              <br />
              {formatDateTime(lastPoint.recorded_at)}
              {lastPoint.route_distance_meters !== null ? (
                <>
                  <br />
                  Route offset: {formatDistance(lastPoint.route_distance_meters)}
                </>
              ) : null}
            </Popup>
          </CircleMarker>
        </MapContainer>
      </div>

      {routeQuery.isError ? (
        <p className="inline-warning" role="alert">
          The planned route could not be loaded: {errorMessage(routeQuery.error)}
        </p>
      ) : null}
      {routeQuery.data?.coordinates_truncated ? (
        <p className="inline-note">
          The planned route was truncated for display; deviation figures still
          use the full geometry server-side.
        </p>
      ) : null}
    </div>
  );
}

export default TripMap;
