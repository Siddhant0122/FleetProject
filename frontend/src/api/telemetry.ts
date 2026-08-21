import { listTripTelemetry } from './trips';
import type { Paginated, TelemetryReading } from '../types/api';

/**
 * Telemetry reads are all trip-scoped in the contract, so this module is a
 * thin façade over the trip endpoints plus the paging logic the charts need.
 */

export type { TelemetryReading };

export function fetchTelemetryPage(
  tripId: string,
  params: { limit?: number; offset?: number; since?: string | null; until?: string | null } = {},
  signal?: AbortSignal,
): Promise<Paginated<TelemetryReading>> {
  return listTripTelemetry(tripId, params, signal);
}

/**
 * Charts need the whole series, but the endpoint is paginated. This walks the
 * pages up to a hard cap so one very long trip cannot spin forever or blow the
 * tab's memory -- the caller is told when the series was cut short.
 */
export interface TelemetrySeries {
  readings: TelemetryReading[];
  total: number;
  truncated: boolean;
}

export async function fetchTelemetrySeries(
  tripId: string,
  options: { pageSize?: number; maxReadings?: number } = {},
  signal?: AbortSignal,
): Promise<TelemetrySeries> {
  const pageSize = options.pageSize ?? 500;
  const maxReadings = options.maxReadings ?? 5_000;

  const readings: TelemetryReading[] = [];
  let offset = 0;
  let total = 0;

  for (;;) {
    const page = await fetchTelemetryPage(tripId, { limit: pageSize, offset }, signal);
    total = page.total;
    readings.push(...page.items);

    if (!page.has_more) break;
    if (readings.length >= maxReadings) {
      return { readings, total, truncated: true };
    }
    // Guard against a server that reports has_more but returns nothing: without
    // this the loop would never advance.
    if (page.items.length === 0) break;
    offset += page.items.length;
  }

  return { readings, total, truncated: false };
}
