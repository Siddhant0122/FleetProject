import { useCallback, useEffect, useRef, useState } from 'react';
import {
  WS_BACKOFF_BASE_MS,
  WS_BACKOFF_MAX_MS,
  WS_CLOSE_FORBIDDEN,
  WS_CLOSE_UNAUTHORIZED,
  WS_PING_INTERVAL_MS,
} from '../utils/constants';
import type { WsStatus } from '../types';

export interface UseWebSocketOptions {
  /** Full ws:// or wss:// URL including the token query param. Null disables. */
  url: string | null;
  onMessage: (raw: string) => void;
  /** Fired for 4401/4403, which are terminal -- the caller should log out. */
  onAuthFailure?: (code: number) => void;
  enabled?: boolean;
}

export interface UseWebSocketResult {
  status: WsStatus;
  /** Number of consecutive reconnect attempts; resets on a successful open. */
  attempt: number;
  send: (data: string) => void;
  /** Force an immediate reconnect, e.g. from a "retry now" button. */
  reconnect: () => void;
}

/**
 * Exponential backoff with full jitter.
 *
 * Jitter matters because every dashboard tab in the fleet reconnects when the
 * server restarts. Without it they would all retry on the same schedule and
 * arrive as a synchronised thundering herd, re-killing the server that just
 * came back. Randomising inside the window spreads them out.
 */
function backoffDelay(attempt: number): number {
  const ceiling = Math.min(WS_BACKOFF_MAX_MS, WS_BACKOFF_BASE_MS * 2 ** attempt);
  return Math.random() * ceiling;
}

/**
 * Generic reconnecting WebSocket. Callbacks are held in refs so that a caller
 * re-rendering with a new inline closure does not tear down a healthy socket.
 */
export function useWebSocket(options: UseWebSocketOptions): UseWebSocketResult {
  const { url, onMessage, onAuthFailure, enabled = true } = options;

  const [status, setStatus] = useState<WsStatus>('closed');
  const [attempt, setAttempt] = useState(0);
  /**
   * Bumped by `reconnect()` to re-run the connect effect. Needed because after
   * a terminal close there is no live socket left to close-and-reopen.
   */
  const [generation, setGeneration] = useState(0);

  const socketRef = useRef<WebSocket | null>(null);
  const reconnectTimerRef = useRef<number | null>(null);
  const pingTimerRef = useRef<number | null>(null);
  const attemptRef = useRef(0);
  /** Set when a terminal close code arrives, to stop the retry loop for good. */
  const terminalRef = useRef(false);
  /** Distinguishes an unmount/url-change teardown from a server-side drop. */
  const intentionalCloseRef = useRef(false);

  const onMessageRef = useRef(onMessage);
  const onAuthFailureRef = useRef(onAuthFailure);
  useEffect(() => {
    onMessageRef.current = onMessage;
    onAuthFailureRef.current = onAuthFailure;
  }, [onMessage, onAuthFailure]);

  const clearTimers = useCallback(() => {
    if (reconnectTimerRef.current !== null) {
      window.clearTimeout(reconnectTimerRef.current);
      reconnectTimerRef.current = null;
    }
    if (pingTimerRef.current !== null) {
      window.clearInterval(pingTimerRef.current);
      pingTimerRef.current = null;
    }
  }, []);

  const send = useCallback((data: string) => {
    const socket = socketRef.current;
    if (socket && socket.readyState === WebSocket.OPEN) socket.send(data);
  }, []);

  useEffect(() => {
    if (!enabled || !url) {
      setStatus('closed');
      return;
    }

    terminalRef.current = false;
    attemptRef.current = 0;
    let disposed = false;

    const connect = (): void => {
      if (disposed || terminalRef.current) return;

      setStatus(attemptRef.current === 0 ? 'connecting' : 'reconnecting');

      const socket = new WebSocket(url);
      socketRef.current = socket;
      intentionalCloseRef.current = false;

      socket.onopen = () => {
        if (disposed) return;
        attemptRef.current = 0;
        setAttempt(0);
        setStatus('open');

        // Heartbeat: keeps intermediaries from reaping an idle connection and
        // gives us a liveness signal on a fleet that is not currently moving.
        pingTimerRef.current = window.setInterval(() => {
          if (socket.readyState === WebSocket.OPEN) {
            socket.send(JSON.stringify({ type: 'ping' }));
          }
        }, WS_PING_INTERVAL_MS);
      };

      socket.onmessage = (event: MessageEvent<string>) => {
        if (disposed) return;
        if (typeof event.data === 'string') onMessageRef.current(event.data);
      };

      socket.onerror = () => {
        // No useful detail is exposed on WS error events by design; the close
        // handler that follows carries the actionable code.
      };

      socket.onclose = (event: CloseEvent) => {
        if (pingTimerRef.current !== null) {
          window.clearInterval(pingTimerRef.current);
          pingTimerRef.current = null;
        }
        socketRef.current = null;
        if (disposed || intentionalCloseRef.current) return;

        // 4401 (bad token) and 4403 (scope violation) will never succeed on a
        // retry. Reconnecting would spin forever against a server that has
        // already refused us, so we stop and let the caller clear the session.
        if (
          event.code === WS_CLOSE_UNAUTHORIZED ||
          event.code === WS_CLOSE_FORBIDDEN
        ) {
          terminalRef.current = true;
          setStatus('closed');
          onAuthFailureRef.current?.(event.code);
          return;
        }

        // Everything else -- 4429 rate limits, network drops, server restarts
        // -- is transient and worth retrying.
        const delay = backoffDelay(attemptRef.current);
        attemptRef.current += 1;
        setAttempt(attemptRef.current);
        setStatus('reconnecting');
        reconnectTimerRef.current = window.setTimeout(connect, delay);
      };
    };

    connect();

    return () => {
      disposed = true;
      intentionalCloseRef.current = true;
      clearTimers();
      const socket = socketRef.current;
      if (socket) {
        // 1000 = normal closure, so the server does not log this as an error.
        if (
          socket.readyState === WebSocket.OPEN ||
          socket.readyState === WebSocket.CONNECTING
        ) {
          socket.close(1000, 'client navigating away');
        }
        socketRef.current = null;
      }
      setStatus('closed');
    };
  }, [url, enabled, clearTimers, generation]);

  /**
   * Tears the current socket down and starts a fresh connect cycle. Going
   * through `generation` rather than closing the socket and relying on the
   * onclose retry means this also works from a terminal state.
   */
  const reconnect = useCallback(() => {
    terminalRef.current = false;
    attemptRef.current = 0;
    setAttempt(0);
    setGeneration((current) => current + 1);
  }, []);

  return { status, attempt, send, reconnect };
}
