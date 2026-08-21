import { Navigate, useLocation } from 'react-router-dom';
import type { ReactNode } from 'react';
import { useAuth } from '../hooks/useAuth';
import Spinner from './Spinner';
import EmptyState from './EmptyState';
import type { Permission } from '../types/api';

interface ProtectedRouteProps {
  children: ReactNode;
  requirePermission?: Permission;
  /** Restricts a route to super admins regardless of permission list. */
  requireSuperAdmin?: boolean;
}

/**
 * Route guard.
 *
 * IMPORTANT: this is a UX affordance ONLY. The backend is the sole authority on
 * authorization -- it re-validates the token and the caller's permissions on
 * every single request. Anyone can edit this check in their own browser, so
 * nothing here protects data; it just avoids showing people screens that would
 * only 403 and avoids pointless requests. Never treat a passing check here as
 * proof the user is allowed to do anything.
 */
export function ProtectedRoute({
  children,
  requirePermission,
  requireSuperAdmin = false,
}: ProtectedRouteProps): JSX.Element {
  const { isAuthenticated, isLoading, hasPermission, isSuperAdmin } = useAuth();
  const location = useLocation();

  // While a stored token is being validated we must not redirect: doing so
  // would bounce every returning user to /login on a hard refresh.
  if (isLoading) {
    return <Spinner block label="Checking your session" />;
  }

  if (!isAuthenticated) {
    // `state.from` lets the login screen send the user back where they aimed.
    return <Navigate to="/login" replace state={{ from: location.pathname }} />;
  }

  if (requireSuperAdmin && !isSuperAdmin) {
    return (
      <EmptyState
        variant="error"
        title="Not available for your account"
        description="This area is restricted to platform super administrators."
      />
    );
  }

  if (requirePermission && !hasPermission(requirePermission)) {
    return (
      <EmptyState
        variant="error"
        title="You do not have access to this page"
        description={'Missing permission: ' + requirePermission}
      />
    );
  }

  return <>{children}</>;
}

export default ProtectedRoute;
