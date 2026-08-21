import { get, patch, post } from './client';
import type {
  CreateUserRequest,
  Paginated,
  UpdateUserRequest,
  User,
  UserCreated,
} from '../types/api';

export interface ListUsersParams {
  limit?: number;
  offset?: number;
  include_inactive?: boolean;
}

export function listOrganizationUsers(
  organizationId: string,
  params: ListUsersParams = {},
  signal?: AbortSignal,
): Promise<Paginated<User>> {
  return get<Paginated<User>>(
    '/organizations/' + organizationId + '/users',
    { ...params },
    signal,
  );
}

export function createOrganizationUser(
  organizationId: string,
  body: CreateUserRequest,
): Promise<UserCreated> {
  return post<UserCreated>('/organizations/' + organizationId + '/users', body);
}

export function updateOrganizationUser(
  organizationId: string,
  userId: string,
  body: UpdateUserRequest,
): Promise<User> {
  return patch<User>('/organizations/' + organizationId + '/users/' + userId, body);
}
