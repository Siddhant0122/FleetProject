import type { PresenceState } from '../types/api';

export const PRESENCE_COLORS: Record<PresenceState, string> = {
  ONLINE: '#16a34a',
  STALE: '#d97706',
  OFFLINE: '#dc2626',
  NEVER_SEEN: '#6b7280',
};

export const PRESENCE_LABELS: Record<PresenceState, string> = {
  ONLINE: 'Online',
  STALE: 'Stale',
  OFFLINE: 'Offline',
  NEVER_SEEN: 'Never seen',
};

export function presenceColor(state: PresenceState): string {
  return PRESENCE_COLORS[state];
}

export function presenceLabel(state: PresenceState): string {
  return PRESENCE_LABELS[state];
}

/**
 * Presence in the snapshot is a server-side computation over
 * `seconds_since_seen`. Once we are streaming we get fresh coordinates without
 * a new snapshot, so this recomputes the badge locally using the same
 * thresholds the server applied -- otherwise a vehicle that just started
 * reporting would keep rendering as OFFLINE until the next page load.
 */
export function presenceFromAge(
  secondsSinceSeen: number | null,
  offlineThresholdSeconds: number,
): PresenceState {
  if (secondsSinceSeen === null) return 'NEVER_SEEN';
  if (secondsSinceSeen <= offlineThresholdSeconds) return 'ONLINE';
  if (secondsSinceSeen <= offlineThresholdSeconds * 3) return 'STALE';
  return 'OFFLINE';
}
