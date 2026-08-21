import { del, get, postMultipart } from './client';
import type { Paginated, Route, RouteDetail, RouteUpload } from '../types/api';

export interface ListRoutesParams {
  limit?: number;
  offset?: number;
  organization_id?: string | null;
}

export function listRoutes(
  params: ListRoutesParams = {},
  signal?: AbortSignal,
): Promise<Paginated<Route>> {
  return get<Paginated<Route>>('/routes', { ...params }, signal);
}

export interface UploadRouteInput {
  file: File;
  name: string;
  description?: string;
  organizationId?: string | null;
}

export function uploadRoute(input: UploadRouteInput): Promise<RouteUpload> {
  const form = new FormData();
  form.append('file', input.file);
  form.append('name', input.name);
  if (input.description) form.append('description', input.description);
  // Only send the org for super admins acting on someone else's behalf; the
  // server infers it from the token otherwise.
  if (input.organizationId) form.append('organization_id', input.organizationId);
  return postMultipart<RouteUpload>('/routes', form);
}

export function getRoute(
  id: string,
  maxPoints?: number,
  signal?: AbortSignal,
): Promise<RouteDetail> {
  return get<RouteDetail>('/routes/' + id, { max_points: maxPoints }, signal);
}

export function deleteRoute(id: string): Promise<void> {
  return del<void>('/routes/' + id);
}
