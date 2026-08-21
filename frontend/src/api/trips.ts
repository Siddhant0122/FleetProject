import { downloadBlob, get, post } from './client';
import type {
  AssignRouteRequest,
  Paginated,
  RouteDeviation,
  StartTripRequest,
  StopTripRequest,
  TelemetryReading,
  Trip,
  TripStatus,
  TripTrack,
} from '../types/api';

export interface ListTripsParams {
  limit?: number;
  offset?: number;
  status?: TripStatus | null;
  vehicle_id?: string | null;
  organization_id?: string | null;
}

export function listTrips(
  params: ListTripsParams = {},
  signal?: AbortSignal,
): Promise<Paginated<Trip>> {
  return get<Paginated<Trip>>('/trips', { ...params }, signal);
}

export function getTrip(id: string, signal?: AbortSignal): Promise<Trip> {
  return get<Trip>('/trips/' + id, undefined, signal);
}

/* --- vehicle-scoped trip operations ------------------------------------- */

export function startVehicleTrip(
  vehicleId: string,
  body: StartTripRequest = {},
): Promise<Trip> {
  return post<Trip>('/vehicles/' + vehicleId + '/trips/start', body);
}

export function stopVehicleTrip(
  vehicleId: string,
  body: StopTripRequest = {},
): Promise<Trip> {
  return post<Trip>('/vehicles/' + vehicleId + '/trips/stop', body);
}

/** Pre-creates a trip in NOT_STARTED so a route can be attached before departure. */
export function createVehicleTrip(
  vehicleId: string,
  body: StartTripRequest = {},
): Promise<Trip> {
  return post<Trip>('/vehicles/' + vehicleId + '/trips', body);
}

export interface ListVehicleTripsParams {
  limit?: number;
  offset?: number;
  status?: TripStatus | null;
}

export function listVehicleTrips(
  vehicleId: string,
  params: ListVehicleTripsParams = {},
  signal?: AbortSignal,
): Promise<Paginated<Trip>> {
  return get<Paginated<Trip>>('/vehicles/' + vehicleId + '/trips', { ...params }, signal);
}

/* --- trip-scoped operations --------------------------------------------- */

export function startTrip(tripId: string): Promise<Trip> {
  return post<Trip>('/trips/' + tripId + '/start');
}

export function assignTripRoute(
  tripId: string,
  body: AssignRouteRequest,
): Promise<Trip> {
  return post<Trip>('/trips/' + tripId + '/route', body);
}

export interface ListTelemetryParams {
  limit?: number;
  offset?: number;
  since?: string | null;
  until?: string | null;
}

export function listTripTelemetry(
  tripId: string,
  params: ListTelemetryParams = {},
  signal?: AbortSignal,
): Promise<Paginated<TelemetryReading>> {
  return get<Paginated<TelemetryReading>>(
    '/trips/' + tripId + '/telemetry',
    { ...params },
    signal,
  );
}

export function getTripTrack(
  tripId: string,
  maxPoints?: number,
  signal?: AbortSignal,
): Promise<TripTrack> {
  return get<TripTrack>('/trips/' + tripId + '/track', { max_points: maxPoints }, signal);
}

export function listTripDeviations(
  tripId: string,
  params: { limit?: number; offset?: number } = {},
  signal?: AbortSignal,
): Promise<Paginated<RouteDeviation>> {
  return get<Paginated<RouteDeviation>>(
    '/trips/' + tripId + '/deviations',
    { ...params },
    signal,
  );
}

/** Triggers a client-side save of the streamed CSV. */
export function exportTripCsv(tripId: string): Promise<void> {
  return downloadBlob('/trips/' + tripId + '/export', 'trip-' + tripId + '.csv');
}
