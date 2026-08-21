import {
  createContext,
  useCallback,
  useContext,
  useMemo,
  useState,
  type ReactNode,
} from 'react';
import type { ToastMessage } from '../types';

interface ToastContextValue {
  notify: (kind: ToastMessage['kind'], text: string) => void;
  success: (text: string) => void;
  error: (text: string) => void;
}

const ToastContext = createContext<ToastContextValue | null>(null);

const TOAST_TTL_MS = 5_000;
let toastSequence = 0;

export function ToastProvider({ children }: { children: ReactNode }): JSX.Element {
  const [toasts, setToasts] = useState<ToastMessage[]>([]);

  const dismiss = useCallback((id: string) => {
    setToasts((current) => current.filter((toast) => toast.id !== id));
  }, []);

  const notify = useCallback(
    (kind: ToastMessage['kind'], text: string) => {
      toastSequence += 1;
      const id = 'toast-' + String(toastSequence);
      setToasts((current) => [...current, { id, kind, text }]);
      window.setTimeout(() => dismiss(id), TOAST_TTL_MS);
    },
    [dismiss],
  );

  const value = useMemo<ToastContextValue>(
    () => ({
      notify,
      success: (text: string) => notify('success', text),
      error: (text: string) => notify('error', text),
    }),
    [notify],
  );

  return (
    <ToastContext.Provider value={value}>
      {children}
      {/*
        aria-live so screen readers announce results of actions (save, delete)
        that otherwise produce no visible focus change. Errors are assertive
        because they usually mean the user's action did not take effect.
      */}
      <div className="toast-region" aria-live="polite" aria-atomic="false">
        {toasts.map((toast) => (
          <div
            key={toast.id}
            className={'toast toast-' + toast.kind}
            role={toast.kind === 'error' ? 'alert' : 'status'}
          >
            <span className="toast-text">{toast.text}</span>
            <button
              type="button"
              className="btn btn-icon"
              onClick={() => dismiss(toast.id)}
              aria-label="Dismiss notification"
            >
              &times;
            </button>
          </div>
        ))}
      </div>
    </ToastContext.Provider>
  );
}

export function useToast(): ToastContextValue {
  const context = useContext(ToastContext);
  if (!context) {
    throw new Error('useToast must be used inside a ToastProvider.');
  }
  return context;
}
