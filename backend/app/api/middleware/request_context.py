"""Request correlation, access logging and timing.

Every request gets a ``request_id`` bound into the logging context, so every log
line emitted while handling it — including ones from deep inside a service, and
including the traceback of an unhandled exception — carries the same id.  That
id is also returned in the response header and in every error body, which turns
"it broke" into a single greppable token.

An inbound ``X-Request-ID`` is honoured so a trace started at the load balancer
or by the frontend survives into these logs.  It is length-capped and
whitelisted to safe characters: it is echoed into a response header, and an
unvalidated header value echoed back is a header-injection vector.

``user_id`` / ``organization_id`` are bound later, by the authentication
dependency, because middleware runs before authentication.  The single access
log line is emitted after the response, by which time the dependency has bound
them — which is why one line at the end beats one at the start.
"""

from __future__ import annotations

import re
import time
import uuid

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

from app.core.logging import bind_log_context, get_logger, log_context

logger = get_logger("app.access")

REQUEST_ID_HEADER = "X-Request-ID"
_SAFE_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")

#: Health probes run every few seconds and would otherwise dominate the logs.
_QUIET_PATHS = frozenset({"/health", "/ready", "/metrics"})


class RequestContextMiddleware(BaseHTTPMiddleware):
    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> Response:
        incoming = request.headers.get(REQUEST_ID_HEADER, "")
        request_id = incoming if _SAFE_REQUEST_ID.match(incoming) else uuid.uuid4().hex

        started = time.perf_counter()
        # Scoped binding: the context is a ContextVar, so concurrent requests
        # each see their own, and the token is reset on the way out rather than
        # leaking into whatever task reuses this coroutine's context.
        with log_context(request_id=request_id):
            # Also stashed on request.state so dependencies can read it without
            # importing the logging module.
            request.state.request_id = request_id
            try:
                response = await call_next(request)
            except Exception:
                # The exception handlers produce the response; this only records
                # the timing for a request that blew up, then re-raises.
                duration_ms = (time.perf_counter() - started) * 1000
                logger.error(
                    "request errored",
                    extra={
                        "http_method": request.method,
                        "http_path": request.url.path,
                        "duration_ms": round(duration_ms, 2),
                    },
                )
                raise

            duration_ms = (time.perf_counter() - started) * 1000
            response.headers[REQUEST_ID_HEADER] = request_id
            # Server-Timing makes the backend duration visible in browser
            # devtools, which is where a "the dashboard is slow" report starts.
            response.headers["Server-Timing"] = f"app;dur={duration_ms:.1f}"

            if request.url.path not in _QUIET_PATHS:
                level = (
                    logger.warning if response.status_code >= 500 else logger.info
                )
                level(
                    "request completed",
                    extra={
                        "http_method": request.method,
                        "http_path": request.url.path,
                        "http_status": response.status_code,
                        "duration_ms": round(duration_ms, 2),
                        "client_ip": _client_ip(request),
                    },
                )
            return response


def _client_ip(request: Request) -> str:
    """Best-effort client IP.

    ``X-Forwarded-For`` is only trustworthy when the app sits behind a proxy
    that *sets* it — a directly-reachable app lets any client forge it.  It is
    used here for logging and for the login rate-limit key, so the deployment
    note matters: run behind a proxy that overwrites this header (see the
    README's deployment section), otherwise an attacker can rotate the value to
    defeat the per-IP login limit.  The leftmost entry is the original client.
    """
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()[:64]
    return request.client.host if request.client else "unknown"


def client_ip(request: Request) -> str:
    """Public accessor for the rate-limiting dependencies."""
    return _client_ip(request)
