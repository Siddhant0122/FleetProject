import { get, post } from './client';
import type {
  ChangePasswordRequest,
  CurrentUser,
  LoginRequest,
  MessageResponse,
  TokenResponse,
} from '../types/api';

export function login(body: LoginRequest): Promise<TokenResponse> {
  return post<TokenResponse>('/auth/login', body);
}

export function fetchCurrentUser(signal?: AbortSignal): Promise<CurrentUser> {
  return get<CurrentUser>('/auth/me', undefined, signal);
}

export function changePassword(body: ChangePasswordRequest): Promise<MessageResponse> {
  return post<MessageResponse>('/auth/password', body);
}
