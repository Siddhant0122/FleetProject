import { useState, type FormEvent } from 'react';
import { useAuth } from '../../hooks/useAuth';
import { errorMessage } from '../../utils/errors';
import Spinner from '../../components/Spinner';

interface LoginFormProps {
  onSuccess: () => void;
}

export function LoginForm({ onSuccess }: LoginFormProps): JSX.Element {
  const { login } = useAuth();
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [isSubmitting, setIsSubmitting] = useState(false);

  const handleSubmit = async (event: FormEvent<HTMLFormElement>): Promise<void> => {
    event.preventDefault();
    setError(null);
    setIsSubmitting(true);
    try {
      await login(email, password);
      onSuccess();
    } catch (cause) {
      // Whatever the server said is shown verbatim; it deliberately does not
      // distinguish "no such user" from "wrong password".
      setError(errorMessage(cause));
    } finally {
      setIsSubmitting(false);
    }
  };

  return (
    <form className="login-form" onSubmit={handleSubmit} noValidate>
      <h1 className="login-title">Sign in</h1>
      <p className="login-subtitle">Fleet Telemetry Platform</p>

      {error ? (
        <div className="form-error" role="alert">
          {error}
        </div>
      ) : null}

      <div className="form-field">
        <label htmlFor="login-email">Email</label>
        <input
          id="login-email"
          name="email"
          type="email"
          autoComplete="username"
          required
          value={email}
          onChange={(event) => setEmail(event.target.value)}
          disabled={isSubmitting}
        />
      </div>

      <div className="form-field">
        <label htmlFor="login-password">Password</label>
        <input
          id="login-password"
          name="password"
          type="password"
          autoComplete="current-password"
          required
          value={password}
          onChange={(event) => setPassword(event.target.value)}
          disabled={isSubmitting}
        />
      </div>

      <button
        type="submit"
        className="btn btn-primary btn-block"
        disabled={isSubmitting || email.length === 0 || password.length === 0}
      >
        {isSubmitting ? <Spinner label="Signing in" /> : 'Sign in'}
      </button>
    </form>
  );
}

export default LoginForm;
