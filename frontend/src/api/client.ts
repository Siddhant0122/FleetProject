import { API_BASE_URL, API_PREFIX } from '../utils/constants';
import { ApiError, apiErrorFromResponse } from '../utils/errors';
import { broadcastSessionCleared, getToken } from '../services/storage';

/**
 * Typed fetch wrapper. Every API call in the app goes through here so that
 * token injection, error-envelope parsing and 401 handling exist in exactly
 * one place.
 */

/** Values a query string can carry. Nullish entries are dropped. */
export type QueryValue = string | number | boolean | null | undefined;
export type QueryParams = Record<string, QueryValue>;

function buildUrl(path: string, query?: QueryParams): string {
  const url = new URL(API_BASE_URL + API_PREFIX + path);
  if (query) {
    for (const [key, value] of Object.entries(query)) {
      // Skipping nullish keeps callers from having to conditionally build
      // param objects -- `organization_id: null` simply means "unscoped".
      if (value === null || value === undefined || value === '') continue;
      url.searchParams.set(key, String(value));
    }
  }
  return url.toString();
}

function authHeaders(extra?: HeadersInit): Headers {
  const headers = new Headers(extra);
  const token = getToken();
  if (token) headers.set('Authorization', 'Bearer ' + token);
  return headers;
}

/**
 * A 401 means the token is gone or expired. Clearing the session here (rather
 * than letting each caller decide) guarantees an expired token bounces the user
 * to /login instead of painting a page full of failed panels.
 *
 * The auth provider listens for the broadcast; see services/storage.ts for why
 * this is an event rather than a direct call.
 */
async function handleResponse(response: Response): Promise<Response> {
  if (response.ok) return response;

  const error = await apiErrorFromResponse(response);
  if (error.isUnauthorized) broadcastSessionCleared();
  throw error;
}

/** Wraps network-level failures so callers only ever catch ApiError. */
async function send(input: string, init: RequestInit): Promise<Response> {
  let response: Response;
  try {
    response = await fetch(input, init);
  } catch (cause) {
    throw new ApiError({
      code: 'network_error',
      message: 'Could not reach the server. Check your connection and try again.',
      status: 0,
      details: { cause: cause instanceof Error ? cause.message : String(cause) },
    });
  }
  return handleResponse(response);
}

async function parseJson<T>(response: Response): Promise<T> {
  // 204 No Content has no body to parse; DELETE endpoints rely on this.
  if (response.status === 204) return undefined as T;
  const text = await response.text();
  if (text.length === 0) return undefined as T;
  return JSON.parse(text) as T;
}

export async function get<T>(
  path: string,
  query?: QueryParams,
  signal?: AbortSignal,
): Promise<T> {
  const response = await send(buildUrl(path, query), {
    method: 'GET',
    headers: authHeaders({ Accept: 'application/json' }),
    signal,
  });
  return parseJson<T>(response);
}

export async function post<T>(
  path: string,
  body?: unknown,
  query?: QueryParams,
): Promise<T> {
  const response = await send(buildUrl(path, query), {
    method: 'POST',
    headers: authHeaders({
      Accept: 'application/json',
      'Content-Type': 'application/json',
    }),
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  return parseJson<T>(response);
}

export async function patch<T>(path: string, body?: unknown): Promise<T> {
  const response = await send(buildUrl(path), {
    method: 'PATCH',
    headers: authHeaders({
      Accept: 'application/json',
      'Content-Type': 'application/json',
    }),
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  return parseJson<T>(response);
}

export async function del<T = void>(path: string): Promise<T> {
  const response = await send(buildUrl(path), {
    method: 'DELETE',
    headers: authHeaders({ Accept: 'application/json' }),
  });
  return parseJson<T>(response);
}

/**
 * Multipart upload. Content-Type is deliberately NOT set: the browser must
 * generate it so the multipart boundary matches the body it builds.
 */
export async function postMultipart<T>(path: string, form: FormData): Promise<T> {
  const response = await send(buildUrl(path), {
    method: 'POST',
    headers: authHeaders({ Accept: 'application/json' }),
    body: form,
  });
  return parseJson<T>(response);
}

/**
 * Streaming download for CSV export.
 *
 * A plain `<a href>` cannot carry the bearer token, so the file is fetched as a
 * blob and handed to a synthetic anchor. The object URL is revoked afterwards
 * to avoid leaking the whole export into memory for the tab's lifetime.
 */
export async function downloadBlob(
  path: string,
  filename: string,
  query?: QueryParams,
): Promise<void> {
  const response = await send(buildUrl(path, query), {
    method: 'GET',
    headers: authHeaders({ Accept: 'text/csv' }),
  });

  const blob = await response.blob();
  const objectUrl = URL.createObjectURL(blob);
  try {
    const anchor = document.createElement('a');
    anchor.href = objectUrl;
    anchor.download = filename;
    anchor.rel = 'noopener';
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
  } finally {
    URL.revokeObjectURL(objectUrl);
  }
}

/**
 * Unauthenticated health probes. These sit outside /api/v1, so they bypass
 * buildUrl entirely.
 */
export async function health(): Promise<boolean> {
  try {
    const response = await fetch(API_BASE_URL + '/health', { method: 'GET' });
    return response.ok;
  } catch {
    return false;
  }
}
