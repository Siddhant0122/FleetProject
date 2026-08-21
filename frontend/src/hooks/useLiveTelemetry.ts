import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { useWebSocket } from './useWebSocket';
import { useAuth } from './useAuth';
import { useOrgScope } from './useOrgScope';
import { LIVE_EVENT_LOG_LIMIT, WS_BASE_URL } from '../utils/constants';
import { humanizeEnum } from '../services/format';
import type { LiveEvent, LiveTelemetry, WsStatus } from '../types';
import type { WsServerMessage } from '../types/api';

export interface UseLiveTelemetryResult {
  /** Latest known position/sensors per vehicle id. */
  positions: Map<string, LiveTelemetry>;
  /** Newest-first, bounded event log. */
  events: LiveEvent[];
  status: WsStatus;
  attempt: number;
  reconnect: () => void;
  /** Server-declared scope from the `connected` frame, once received. */
  scope: 'organization' | 'all' | null;
}

let eventSequence = 0;
function nextEventId(): string {
  eventSequence += 1;
  return 'evt-' + String(eventSequence);
}

/**
 * Subscribes to /ws/live and maintains live fleet state.
 *
 * The map is snapshot-then-stream: the initial positions come from a single
 * REST snapshot, and every subsequent update arrives over this socket. We do
 * not poll. Polling a fleet of vehicles reporting every few seconds would
 * either lag badly behind the data or hammer the API with full snapshots to
 * discover a handful of changed coordinates.
 */
export function useLiveTelemetry(): UseLiveTelemetryResult {
  const { token, logout } = useAuth();
  const { organizationId } = useOrgScope();
  const queryClient = useQueryClient();

  const [positions, setPositions] = useState<Map<string, LiveTelemetry>>(new Map());
  const [events, setEvents] = useState<LiveEvent[]>([]);
  const [scope, setScope] = useState<'organization' | 'all' | null>(null);

  // Telemetry can arrive far faster than React can paint. Buffering the newest
  // reading per vehicle in a ref and committing whole batches on an animation
  // frame keeps a busy fleet from queueing one render per message.
  const pendingRef = useRef<Map<string, LiveTelemetry>>(new Map());
  const frameRef = useRef<number | null>(null);

  const flush = useCallback(() => {
    frameRef.current = null;
    const pending = pendingRef.current;
    if (pending.size === 0) return;
    pendingRef.current = new Map();

    setPositions((current) => {
      const next = new Map(current);
      for (const [vehicleId, reading] of pending) next.set(vehicleId, reading);
      return next;
    });
  }, []);

  const scheduleFlush = useCallback(() => {
    if (frameRef.current !== null) return;
    frameRef.current = window.requestAnimationFrame(flush);
  }, [flush]);

  // A frame queued as the component unmounts would fire a setState on a dead
  // component, so it is cancelled explicitly.
  useEffect(
    () => () => {
      if (frameRef.current !== null) window.cancelAnimationFrame(frameRef.current);
    },
    [],
  );

  const pushEvent = useCallback((event: LiveEvent) => {
    setEvents((current) => {
      const next = [event, ...current];
      // Bounded so a long-lived dashboard tab cannot grow without limit.
      return next.length > LIVE_EVENT_LOG_LIMIT
        ? next.slice(0, LIVE_EVENT_LOG_LIMIT)
        : next;
    });
  }, []);

  const handleMessage = useCallback(
    (raw: string) => {
      let message: WsServerMessage;
      try {
        message = JSON.parse(raw) as WsServerMessage;
      } catch {
        // A malformed frame is not worth tearing the socket down over.
        return;
      }

      switch (message.type) {
        case 'connected': {
          setScope(message.scope);
          pushEvent({
            id: nextEventId(),
            kind: 'connected',
            label: 'Stream connected',
            detail: 'Scope: ' + message.scope,
            at: message.server_time,
          });
          break;
        }

        case 'telemetry': {
          pendingRef.current.set(message.vehicle_id, {
            vehicleId: message.vehicle_id,
            tripId: message.trip_id,
            latitude: message.latitude,
            longitude: message.longitude,
            temperatureC: message.temperature_c,
            humidityPct: message.humidity_pct,
            dewPointC: message.dew_point_c,
            elevationM: message.elevation_m,
            routeDistanceMeters: message.route_distance_meters,
            offRoute: message.off_route,
            recordedAt: message.recorded_at,
            receivedAt: Date.now(),
          });
          scheduleFlush();
          // Deliberately not logged as an event: telemetry is high-volume and
          // would flood the log out of usefulness within seconds.
          break;
        }

        case 'alert': {
          pushEvent({
            id: nextEventId(),
            kind: 'alert',
            label: humanizeEnum(message.alert_type) + ' (' + message.severity + ')',
            detail: message.title,
            at: message.created_at,
          });
          // A new alert changes both the feed and the dashboard's open-alert
          // count, so let TanStack Query refetch rather than patching caches.
          void queryClient.invalidateQueries({ queryKey: ['alerts'] });
          break;
        }

        case 'trip': {
          pushEvent({
            id: nextEventId(),
            kind: 'trip',
            label: 'Trip ' + humanizeEnum(message.status),
            detail: 'Vehicle ' + message.vehicle_id,
            at: message.occurred_at,
          });
          // Trip transitions change trip lists, the vehicle's active_trip_id
          // and the fleet snapshot's active-trip counts.
          void queryClient.invalidateQueries({ queryKey: ['trips'] });
          void queryClient.invalidateQueries({ queryKey: ['vehicles'] });
          void queryClient.invalidateQueries({ queryKey: ['fleet-snapshot'] });
          break;
        }

        case 'error': {
          pushEvent({
            id: nextEventId(),
            kind: 'error',
            label: 'Stream error: ' + message.code,
            detail: message.message,
            at: new Date().toISOString(),
          });
          break;
        }

        case 'pong':
          // Heartbeat acknowledgement; nothing to surface.
          break;
      }
    },
    [pushEvent, scheduleFlush, queryClient],
  );

  /**
   * The JWT travels in the query string because the browser WebSocket API
   * gives us no way to set an Authorization header on the upgrade request.
   * The only other option is a post-connect auth frame, and the contract
   * specifies the query param. Note this does put the token in server access
   * logs, which is why these tokens are short-lived.
   */
  const url = useMemo(() => {
    if (!token) return null;
    const wsUrl = new URL('/ws/live', WS_BASE_URL);
    wsUrl.searchParams.set('token', token);
    if (organizationId) wsUrl.searchParams.set('organization_id', organizationId);
    return wsUrl.toString();
  }, [token, organizationId]);

  const handleAuthFailure = useCallback(() => {
    // The socket refused our token, so the REST session is dead too.
    logout();
  }, [logout]);

  const { status, attempt, reconnect } = useWebSocket({
    url,
    onMessage: handleMessage,
    onAuthFailure: handleAuthFailure,
    enabled: token !== null,
  });

  return { positions, events, status, attempt, reconnect, scope };
}
