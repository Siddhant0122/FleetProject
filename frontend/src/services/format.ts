/** Presentation-only helpers. Everything tolerates null so tables stay quiet. */

const DASH = '—';

export function formatDateTime(iso: string | null | undefined): string {
  if (!iso) return DASH;
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return DASH;
  return date.toLocaleString(undefined, {
    year: 'numeric',
    month: 'short',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  });
}

export function formatTime(iso: string | null | undefined): string {
  if (!iso) return DASH;
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return DASH;
  return date.toLocaleTimeString(undefined, {
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  });
}

/** Short relative age, e.g. "12s ago", "4m ago". */
export function formatRelative(iso: string | null | undefined): string {
  if (!iso) return 'never';
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return DASH;
  const seconds = Math.max(0, Math.round((Date.now() - date.getTime()) / 1000));
  return formatDuration(seconds) + ' ago';
}

export function formatDuration(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds)) {
    return DASH;
  }
  const total = Math.max(0, Math.round(seconds));
  if (total < 60) return String(total) + 's';

  const minutes = Math.floor(total / 60);
  if (minutes < 60) return String(minutes) + 'm ' + String(total % 60) + 's';

  const hours = Math.floor(minutes / 60);
  if (hours < 24) return String(hours) + 'h ' + String(minutes % 60) + 'm';

  const days = Math.floor(hours / 24);
  return String(days) + 'd ' + String(hours % 24) + 'h';
}

export function formatDistance(meters: number | null | undefined): string {
  if (meters === null || meters === undefined || !Number.isFinite(meters)) {
    return DASH;
  }
  if (Math.abs(meters) < 1000) return meters.toFixed(0) + ' m';
  return (meters / 1000).toFixed(2) + ' km';
}

export function formatNumber(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return DASH;
  return value.toLocaleString();
}

export function formatTemperature(celsius: number | null | undefined): string {
  if (celsius === null || celsius === undefined || !Number.isFinite(celsius)) {
    return DASH;
  }
  return celsius.toFixed(1) + ' °C';
}

export function formatPercent(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return DASH;
  return value.toFixed(1) + '%';
}

export function formatElevation(meters: number | null | undefined): string {
  if (meters === null || meters === undefined || !Number.isFinite(meters)) return DASH;
  return meters.toFixed(0) + ' m';
}

export function formatCoordinate(lat: number, lon: number): string {
  return lat.toFixed(5) + ', ' + lon.toFixed(5);
}

export function formatBytes(bytes: number): string {
  if (bytes < 1024) return String(bytes) + ' B';
  if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + ' KiB';
  return (bytes / (1024 * 1024)).toFixed(2) + ' MiB';
}

/** Turns SCREAMING_SNAKE enum values into human labels. */
export function humanizeEnum(value: string): string {
  return value
    .toLowerCase()
    .split('_')
    .map((word) => (word.length > 0 ? word[0]!.toUpperCase() + word.slice(1) : word))
    .join(' ');
}

export { DASH };
