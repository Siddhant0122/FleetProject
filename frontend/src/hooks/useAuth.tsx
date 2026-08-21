import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { fetchCurrentUser, login as loginRequest } from '../api/auth';
import {
  clearToken,
  getToken,
  onSessionCleared,
  setToken,
} from '../services/storage';
import type { CurrentUser, Permission } from '../types/api';

interface AuthContextValue {
  user: CurrentUser | null;
  token: string | null;
  isLoading: boolean;
  isAuthenticated: boolean;
  login: (email: string, password: string) => Promise<void>;
  logout: () => void;
  /**
   * UX-only convenience. The backend re-checks every permission on every
   * request; this exists purely so we do not render buttons that are
   * guaranteed to 403.
   */
  hasPermission: (permission: Permission) => boolean;
  isSuperAdmin: boolean;
}

const AuthContext = createContext<AuthContextValue | null>(null);

export function AuthProvider({ children }: { children: ReactNode }): JSX.Element {
  const [token, setTokenState] = useState<string | null>(() => getToken());
  const [user, setUser] = useState<CurrentUser | null>(null);
  // Starts true when a stored token needs validating, so ProtectedRoute waits
  // instead of bouncing a returning user straight to /login.
  const [isLoading, setIsLoading] = useState<boolean>(() => getToken() !== null);
  const queryClient = useQueryClient();

  const logout = useCallback(() => {
    clearToken();
    setTokenState(null);
    setUser(null);
    // Cached tenant data must not survive a session change.
    queryClient.clear();
  }, [queryClient]);

  /**
   * A stored token is never trusted on its own. We do not decode the JWT to
   * read the role or expiry -- a client-side decode tells us nothing the server
   * agrees with. Instead we ask /auth/me, which both validates the token and
   * gives us the authoritative user record.
   */
  useEffect(() => {
    const stored = getToken();
    if (!stored) {
      setIsLoading(false);
      return;
    }

    const controller = new AbortController();
    let cancelled = false;

    setIsLoading(true);
    fetchCurrentUser(controller.signal)
      .then((current) => {
        if (cancelled) return;
        setUser(current);
        setTokenState(stored);
      })
      .catch(() => {
        // Any failure here means the token is unusable. The client already
        // cleared storage on a 401; this covers the rest.
        if (cancelled) return;
        clearToken();
        setTokenState(null);
        setUser(null);
      })
      .finally(() => {
        if (!cancelled) setIsLoading(false);
      });

    return () => {
      cancelled = true;
      controller.abort();
    };
    // Runs once on mount: later token changes come from login/logout, which
    // already set the user themselves.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  /** The fetch wrapper broadcasts when it sees a 401 mid-session. */
  useEffect(() => onSessionCleared(() => logout()), [logout]);

  const login = useCallback(
    async (email: string, password: string): Promise<void> => {
      const response = await loginRequest({ email, password });
      setToken(response.access_token);
      setTokenState(response.access_token);
      setUser(response.user);
      setIsLoading(false);
    },
    [],
  );

  const hasPermission = useCallback(
    (permission: Permission): boolean => user?.permissions.includes(permission) ?? false,
    [user],
  );

  const value = useMemo<AuthContextValue>(
    () => ({
      user,
      token,
      isLoading,
      isAuthenticated: user !== null && token !== null,
      login,
      logout,
      hasPermission,
      isSuperAdmin: user?.role === 'SUPER_ADMIN',
    }),
    [user, token, isLoading, login, logout, hasPermission],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthContextValue {
  const context = useContext(AuthContext);
  if (!context) {
    throw new Error('useAuth must be used inside an AuthProvider.');
  }
  return context;
}
