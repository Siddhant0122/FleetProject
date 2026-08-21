/** Values read from Vite's build-time env, with local-dev defaults. */
export const API_BASE_URL: string =
  import.meta.env.VITE_API_BASE_URL ?? 'http://localhost:8000';

export const WS_BASE_URL: string =
  import.meta.env.VITE_WS_BASE_URL ?? 'ws://localhost:8000';

export const API_PREFIX = '/api/v1';

/** One key, one token. Anything else invites two sources of truth. */
export const TOKEN_STORAGE_KEY = 'fleet.access_token';

export const DEFAULT_PAGE_SIZE = 25;
export const PAGE_SIZE_OPTIONS = [10, 25, 50, 100] as const;

/* --- WebSocket tuning ---------------------------------------------------- */

export const WS_PING_INTERVAL_MS = 25_000;
export const WS_BACKOFF_BASE_MS = 1_000;
export const WS_BACKOFF_MAX_MS = 30_000;

/**
 * Close codes the server uses. 4401/4403 are terminal: the token is bad or the
 * requested scope is not ours, and reconnecting will never fix either.
 */
export const WS_CLOSE_UNAUTHORIZED = 4401;
export const WS_CLOSE_FORBIDDEN = 4403;
export const WS_CLOSE_RATE_LIMITED = 4429;

/** Cap on the in-memory event log so a chatty fleet cannot exhaust the tab. */
export const LIVE_EVENT_LOG_LIMIT = 200;

/* --- Maps ---------------------------------------------------------------- */

/** Roughly the centre of the contiguous US -- only used when we have no data. */
export const MAP_FALLBACK_CENTER: [number, number] = [39.8283, -98.5795];
export const MAP_FALLBACK_ZOOM = 4;
export const OSM_TILE_URL = 'https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png';
export const OSM_ATTRIBUTION =
  '&copy; OpenStreetMap contributors';

/** Fallback when no deviation record tells us the trip's real threshold. */
export const DEFAULT_DEVIATION_THRESHOLD_METERS = 100;

/* --- Uploads ------------------------------------------------------------- */

export const KML_MAX_BYTES = 2 * 1024 * 1024;
export const KML_ACCEPT = '.kml';

/** Points requested for map geometry -- enough shape, bounded payload. */
export const TRACK_MAX_POINTS = 2_000;
export const ROUTE_MAX_POINTS = 2_000;
