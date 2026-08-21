import type { ApiErrorEnvelope } from '../types/api';

/**
 * Typed wrapper around the server error envelope. Carrying `code` (not just a
 * message) lets call sites branch on failure kinds without string matching.
 */
export class ApiError extends Error {
  readonly code: string;
  readonly status: number;
  readonly details?: Record<string, unknown>;
  readonly requestId?: string;
  /** Seconds from the Retry-After header, present on 429s. */
  readonly retryAfterSeconds?: number;

  constructor(params: {
    code: string;
    message: string;
    status: number;
    details?: Record<string, unknown>;
    requestId?: string;
    retryAfterSeconds?: number;
  }) {
    super(params.message);
    this.name = 'ApiError';
    this.code = params.code;
    this.status = params.status;
    this.details = params.details;
    this.requestId = params.requestId;
    this.retryAfterSeconds = params.retryAfterSeconds;
  }

  get isUnauthorized(): boolean {
    return this.status === 401;
  }

  get isForbidden(): boolean {
    return this.status === 403;
  }

  get isNotFound(): boolean {
    return this.status === 404;
  }

  get isRateLimited(): boolean {
    return this.status === 429;
  }
}

/** Type guard so components can render `code`/`requestId` when available. */
export function isApiError(value: unknown): value is ApiError {
  return value instanceof ApiError;
}

function isErrorEnvelope(value: unknown): value is ApiErrorEnvelope {
  if (typeof value !== 'object' || value === null) return false;
  const envelope = (value as { error?: unknown }).error;
  if (typeof envelope !== 'object' || envelope === null) return false;
  return typeof (envelope as { message?: unknown }).message === 'string';
}

/**
 * Turns any thrown value into a displayable string. Every data view routes its
 * error state through this so a stray non-Error rejection cannot end up
 * rendered as an object literal.
 */
export function errorMessage(error: unknown): string {
  if (isApiError(error)) {
    if (error.isRateLimited && error.retryAfterSeconds !== undefined) {
      return error.message + ' Retry in ' + String(error.retryAfterSeconds) + 's.';
    }
    return error.message;
  }
  if (error instanceof Error) return error.message;
  if (typeof error === 'string') return error;
  return 'Something went wrong.';
}

/** Best-effort parse of a response body into an ApiError. */
export async function apiErrorFromResponse(response: Response): Promise<ApiError> {
  let body: unknown = null;
  try {
    body = await response.json();
  } catch {
    // Non-JSON error bodies happen for proxy-level failures (502/504 HTML
    // pages). Fall through to the status-derived defaults below.
  }

  const retryAfterRaw = response.headers.get('Retry-After');
  const parsedRetryAfter = retryAfterRaw ? Number.parseInt(retryAfterRaw, 10) : Number.NaN;
  const retryAfterSeconds = Number.isFinite(parsedRetryAfter) ? parsedRetryAfter : undefined;

  if (isErrorEnvelope(body)) {
    return new ApiError({
      code: body.error.code,
      message: body.error.message,
      status: response.status,
      details: body.error.details,
      requestId: body.error.request_id,
      retryAfterSeconds,
    });
  }

  return new ApiError({
    code: 'http_' + String(response.status),
    message: response.statusText || 'Request failed with status ' + String(response.status) + '.',
    status: response.status,
    retryAfterSeconds,
  });
}
