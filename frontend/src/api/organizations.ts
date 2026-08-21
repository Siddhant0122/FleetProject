import { get, patch, post } from './client';
import type {
  CreateOrganizationRequest,
  Organization,
  OrganizationSummary,
  Paginated,
  UpdateOrganizationRequest,
} from '../types/api';

export interface ListOrganizationsParams {
  limit?: number;
  offset?: number;
  include_inactive?: boolean;
}

export function listOrganizations(
  params: ListOrganizationsParams = {},
  signal?: AbortSignal,
): Promise<Paginated<OrganizationSummary>> {
  return get<Paginated<OrganizationSummary>>('/organizations', { ...params }, signal);
}

export function createOrganization(
  body: CreateOrganizationRequest,
): Promise<Organization> {
  return post<Organization>('/organizations', body);
}

export function getOrganization(
  id: string,
  signal?: AbortSignal,
): Promise<Organization> {
  return get<Organization>('/organizations/' + id, undefined, signal);
}

export function updateOrganization(
  id: string,
  body: UpdateOrganizationRequest,
): Promise<Organization> {
  return patch<Organization>('/organizations/' + id, body);
}
