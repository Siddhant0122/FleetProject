import { TOKEN_STORAGE_KEY } from '../utils/constants';

/**
 * All token persistence funnels through here so there is exactly one storage
 * key in the app. localStorage is readable by any script on the origin, which
 * is an accepted tradeoff for this SPA: the alternative (an httpOnly cookie)
 * needs the backend to set it, and the contract issues a bearer token.
 */

const CLEARED_EVENT = 'fleet:session-cleared';

export function getToken(): string | null {
  try {
    return window.localStorage.getItem(TOKEN_STORAGE_KEY);
  } catch {
    // Safari private mode and hardened browser configs throw on access.
    return null;
  }
}

export function setToken(token: string): void {
  try {
    window.localStorage.setItem(TOKEN_STORAGE_KEY, token);
  } catch {
    // Non-fatal: the session simply will not survive a reload.
  }
}

export function clearToken(): void {
  try {
    window.localStorage.removeItem(TOKEN_STORAGE_KEY);
  } catch {
    // Nothing to do -- there was no usable storage to begin with.
  }
}

/**
 * The fetch wrapper lives outside React, so when it sees a 401 it cannot call
 * `logout()` directly. It broadcasts on `window` instead and the auth provider
 * listens. This keeps the client dependency-free and avoids a circular import
 * between api/client.ts and hooks/useAuth.tsx.
 */
export function broadcastSessionCleared(): void {
  clearToken();
  window.dispatchEvent(new Event(CLEARED_EVENT));
}

export function onSessionCleared(handler: () => void): () => void {
  window.addEventListener(CLEARED_EVENT, handler);
  return () => window.removeEventListener(CLEARED_EVENT, handler);
}
