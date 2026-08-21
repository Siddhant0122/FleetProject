import { useEffect, useMemo, useRef } from 'react';
import { MapContainer, Marker, Popup, TileLayer, useMap } from 'react-leaflet';
import L from 'leaflet';
import 'leaflet/dist/leaflet.css';
import ConnectionIndicator from '../../components/ConnectionIndicator';
import EmptyState from '../../components/EmptyState';
import PresenceBadge from '../vehicles/PresenceBadge';
import { boundsOf } from '../../services/geo';
import {
  MAP_FALLBACK_CENTER,
  MAP_FALLBACK_ZOOM,
  OSM_ATTRIBUTION,
  OSM_TILE_URL,
} from '../../utils/constants';
import { presenceColor, presenceFromAge } from '../../utils/presence';
import {
  formatCoordinate,
  formatElevation,
  formatPercent,
  formatRelative,
  formatTemperature,
} from '../../services/format';
import type { LiveTelemetry, WsStatus } from '../../types';
import type { PresenceState, Vehicle } from '../../types/api';

/**
 * Leaflet's default marker points at PNG files it resolves relative to the CSS.
 * Under Vite's bundling those URLs break and every marker renders as a broken
 * image. Building the icon from inline SVG sidesteps asset resolution entirely
 * and lets us colour markers by presence for free.
 */
function presenceIcon(color: string, isMoving: boolean): L.DivIcon {
  const svg =
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="28" height="28">' +
    '<circle cx="12" cy="12" r="7" fill="' +
    color +
    '" stroke="#ffffff" stroke-width="2.5" />' +
    (isMoving
      ? '<circle cx="12" cy="12" r="10.5" fill="none" stroke="' +
        color +
        '" stroke-width="1.5" opacity="0.55" />'
      : '') +
    '</svg>';

  return L.divIcon({
    html: svg,
    className: 'vehicle-marker',
    iconSize: [28, 28],
    iconAnchor: [14, 14],
    popupAnchor: [0, -14],
  });
}

/**
 * Fits the viewport to the fleet exactly once.
 *
 * Refitting on every telemetry frame would yank the map out from under anyone
 * who has panned or zoomed to inspect a vehicle, so after the first successful
 * fit this becomes a no-op for the life of the component.
 */
function FitBoundsOnce({ vehicles }: { vehicles: FleetMarker[] }): null {
  const map = useMap();
  const hasFitted = useRef(false);

  useEffect(() => {
    if (hasFitted.current) return;
    const positioned = vehicles.filter((v) => v.latitude !== null && v.longitude !== null);
    if (positioned.length === 0) return;

    const bounds = boundsOf(
      positioned.map((v) => ({ latitude: v.latitude!, longitude: v.longitude! })),
    );
    if (!bounds) return;

    hasFitted.current = true;
    // maxZoom keeps a single-vehicle fleet from zooming to street level.
    map.fitBounds(bounds, { padding: [40, 40], maxZoom: 14 });
  }, [vehicles, map]);

  return null;
}

interface FleetMarker {
  id: string;
  name: string;
  deviceCode: string;
  presence: PresenceState;
  latitude: number | null;
  longitude: number | null;
  lastSeenAt: string | null;
  live: LiveTelemetry | null;
}

interface LiveMapProps {
  vehicles: Vehicle[];
  positions: Map<string, LiveTelemetry>;
  offlineThresholdSeconds: number;
  status: WsStatus;
  attempt?: number;
  onReconnect?: () => void;
  height?: number;
}

/**
 * Snapshot-then-stream fleet map.
 *
 * Initial marker placement comes from the REST fleet snapshot; every movement
 * after that arrives over the WebSocket. There is no polling: at telemetry
 * rates, polling would either show visibly stale positions or re-download the
 * entire fleet repeatedly to find a few changed coordinates.
 */
export function LiveMap({
  vehicles,
  positions,
  offlineThresholdSeconds,
  status,
  attempt,
  onReconnect,
  height = 480,
}: LiveMapProps): JSX.Element {
  /**
   * Live WS readings win over the snapshot, since the snapshot is a point-in-time
   * read that is stale the moment the socket delivers anything newer.
   */
  const markers = useMemo<FleetMarker[]>(
    () =>
      vehicles.map((vehicle) => {
        const live = positions.get(vehicle.id) ?? null;

        if (live) {
          const ageSeconds = (Date.now() - new Date(live.recordedAt).getTime()) / 1000;
          return {
            id: vehicle.id,
            name: vehicle.name,
            deviceCode: vehicle.device_code,
            presence: presenceFromAge(ageSeconds, offlineThresholdSeconds),
            latitude: live.latitude,
            longitude: live.longitude,
            lastSeenAt: live.recordedAt,
            live,
          };
        }

        return {
          id: vehicle.id,
          name: vehicle.name,
          deviceCode: vehicle.device_code,
          presence: vehicle.presence,
          latitude: vehicle.last_position?.latitude ?? null,
          longitude: vehicle.last_position?.longitude ?? null,
          lastSeenAt: vehicle.last_seen_at,
          live: null,
        };
      }),
    [vehicles, positions, offlineThresholdSeconds],
  );

  const positioned = markers.filter(
    (marker) => marker.latitude !== null && marker.longitude !== null,
  );

  return (
    <div className="live-map">
      <div className="live-map-header">
        <div className="live-map-meta">
          <span>
            {positioned.length} of {markers.length} vehicles located
          </span>
        </div>
        <ConnectionIndicator status={status} attempt={attempt} onReconnect={onReconnect} />
      </div>

      {markers.length === 0 ? (
        <EmptyState
          title="No vehicles to display"
          description="Register a vehicle to see it on the live map."
        />
      ) : (
        <div className="live-map-canvas" style={{ height: height + 'px' }}>
          <MapContainer
            center={MAP_FALLBACK_CENTER}
            zoom={MAP_FALLBACK_ZOOM}
            scrollWheelZoom
            style={{ height: '100%', width: '100%' }}
          >
            <TileLayer url={OSM_TILE_URL} attribution={OSM_ATTRIBUTION} />
            <FitBoundsOnce vehicles={markers} />

            {positioned.map((marker) => (
              <Marker
                key={marker.id}
                position={[marker.latitude!, marker.longitude!]}
                icon={presenceIcon(presenceColor(marker.presence), marker.live !== null)}
              >
                <Popup>
                  <div className="map-popup">
                    <strong className="map-popup-title">{marker.name}</strong>
                    <div className="map-popup-row">
                      <code>{marker.deviceCode}</code>
                    </div>
                    <div className="map-popup-row">
                      <PresenceBadge
                        presence={marker.presence}
                        lastSeenAt={marker.lastSeenAt}
                      />
                    </div>
                    <dl className="map-popup-list">
                      <dt>Position</dt>
                      <dd>
                        {formatCoordinate(marker.latitude!, marker.longitude!)}
                      </dd>
                      <dt>Last seen</dt>
                      <dd>{formatRelative(marker.lastSeenAt)}</dd>
                      {marker.live ? (
                        <>
                          <dt>Temperature</dt>
                          <dd>{formatTemperature(marker.live.temperatureC)}</dd>
                          <dt>Humidity</dt>
                          <dd>{formatPercent(marker.live.humidityPct)}</dd>
                          <dt>Dew point</dt>
                          <dd>{formatTemperature(marker.live.dewPointC)}</dd>
                          <dt>Elevation</dt>
                          <dd>{formatElevation(marker.live.elevationM)}</dd>
                          {marker.live.offRoute ? (
                            <>
                              <dt>Route</dt>
                              <dd className="text-danger">Off planned route</dd>
                            </>
                          ) : null}
                        </>
                      ) : null}
                    </dl>
                  </div>
                </Popup>
              </Marker>
            ))}
          </MapContainer>
        </div>
      )}
    </div>
  );
}

export default LiveMap;
