import { get } from './client';
import type { Alert, AlertType, Paginated } from '../types/api';

export interface ListAlertsParams {
  limit?: number;
  offset?: number;
  alert_type?: AlertType | null;
  vehicle_id?: string | null;
  trip_id?: string | null;
  organization_id?: string | null;
}

export function listAlerts(
  params: ListAlertsParams = {},
  signal?: AbortSignal,
): Promise<Paginated<Alert>> {
  return get<Paginated<Alert>>('/alerts', { ...params }, signal);
}
