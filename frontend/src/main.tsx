import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { BrowserRouter } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import App from './App';
import { AuthProvider } from './hooks/useAuth';
import { OrgScopeProvider } from './hooks/useOrgScope';
import { ToastProvider } from './components/Toast';
import ErrorBoundary from './components/ErrorBoundary';
import { ApiError } from './utils/errors';
import './index.css';

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      // Live data arrives over the WebSocket, so aggressive refetching on
      // window focus would mostly re-fetch what the stream already delivered.
      refetchOnWindowFocus: false,
      staleTime: 30_000,
      retry: (failureCount, error) => {
        // 4xx responses are the server telling us the request itself is wrong;
        // retrying cannot change the answer. 401 has already cleared the
        // session by this point.
        if (error instanceof ApiError) {
          if (error.status >= 400 && error.status < 500 && !error.isRateLimited) {
            return false;
          }
        }
        return failureCount < 2;
      },
    },
    mutations: {
      // Mutations are user-initiated and often non-idempotent; a silent retry
      // could double-create. The user can press the button again.
      retry: false,
    },
  },
});

const container = document.getElementById('root');
if (!container) {
  throw new Error('Root element #root is missing from index.html.');
}

createRoot(container).render(
  <StrictMode>
    <ErrorBoundary>
      <QueryClientProvider client={queryClient}>
        <BrowserRouter>
          {/* AuthProvider must sit inside the router: it navigates on logout. */}
          <AuthProvider>
            <OrgScopeProvider>
              <ToastProvider>
                <App />
              </ToastProvider>
            </OrgScopeProvider>
          </AuthProvider>
        </BrowserRouter>
      </QueryClientProvider>
    </ErrorBoundary>
  </StrictMode>,
);
