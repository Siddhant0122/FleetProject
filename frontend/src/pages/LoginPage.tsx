import { Navigate, useLocation, useNavigate } from 'react-router-dom';
import LoginForm from '../features/auth/LoginForm';
import Spinner from '../components/Spinner';
import { useAuth } from '../hooks/useAuth';

interface LocationState {
  from?: string;
}

export function LoginPage(): JSX.Element {
  const { isAuthenticated, isLoading } = useAuth();
  const navigate = useNavigate();
  const location = useLocation();

  // Set by ProtectedRoute so a deep link survives the login detour.
  const state = location.state as LocationState | null;
  const redirectTo = state?.from ?? '/';

  if (isLoading) return <Spinner block label="Checking your session" />;
  if (isAuthenticated) return <Navigate to={redirectTo} replace />;

  return (
    <div className="login-page">
      <div className="login-card">
        <LoginForm onSuccess={() => navigate(redirectTo, { replace: true })} />
      </div>
    </div>
  );
}

export default LoginPage;
