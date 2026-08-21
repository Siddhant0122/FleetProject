import { get, patch, post } from './client';
import type {
  CreateVehicleRequest,
  FleetSnapshot,
  Paginated,
  UpdateVehicleRequest,
  Vehicle,
} from '../types/api';

export interface ListVehiclesParams {
  limit?: number;
  offset?: number;
  search?: string;
  include_inactive?: boolean;
  /** Super-admin org scope; null means "every organization". */
  organization_id?: string | null;
}

export function listVehicles(
  params: ListVehiclesParams = {},
  signal?: AbortSignal,
): Promise<Paginated<Vehicle>> {
  return get<Paginated<Vehicle>>('/vehicles', { ...params }, signal);
}

export function getFleetSnapshot(
  organizationId?: string | null,
  signal?: AbortSignal,
): Promise<FleetSnapshot> {
  return get<FleetSnapshot>('/fleet/snapshot', { organization_id: organizationId }, signal);
}

export function createVehicle(body: CreateVehicleRequest): Promise<Vehicle> {
  return post<Vehicle>('/vehicles', body);
}

export function getVehicle(id: string, signal?: AbortSignal): Promise<Vehicle> {
  return get<Vehicle>('/vehicles/' + id, undefined, signal);
}

export function updateVehicle(
  id: string,
  body: UpdateVehicleRequest,
): Promise<Vehicle> {
  return patch<Vehicle>('/vehicles/' + id, body);
}
