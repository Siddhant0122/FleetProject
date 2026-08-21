import { Link } from 'react-router-dom';

export function NotFoundPage(): JSX.Element {
  return (
    <div className="page">
      <div className="not-found">
        <h1>Page not found</h1>
        <p>That URL does not match anything in the console.</p>
        <Link to="/" className="btn btn-primary">
          Back to dashboard
        </Link>
      </div>
    </div>
  );
}

export default NotFoundPage;
