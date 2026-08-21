"""Rate-limit enforcement as reusable FastAPI dependencies.

Why dependencies and not ASGI middleware
----------------------------------------
Middleware runs before authentication and before routing.  That makes it
structurally unable to do two things this system needs:

* **Key on identity.**  The API limit is per *user*, not per IP — a fleet office
  behind one NAT would otherwise share a single budget and lock each other out.
  The user is only known after the auth dependency has run.
* **Apply the right policy.**  Login (5/min/IP), writes (30/min/user), export
  (10/min/user) and uploads (10/5min/user) have different budgets.  Middleware
  would have to re-derive which endpoint it is looking at by matching paths —
  duplicating the router, and drifting from it the first time a path changes.

As dependencies, the policy is declared next to the endpoint it protects and it
composes with the auth dependency it needs.  Cross-cutting concerns that need
request *identity* belong in the dependency graph; ones that only need the raw
request (correlation ids, timing) belong in middleware — which is exactly how
``request_context`` is written.

Note there is deliberately **no** ``from __future__ import annotations`` in this
module.  These factories build dependency callables at import time, and FastAPI
resolves their annotations against the *defining module's* globals; postponed
(string) annotations inside a closure cannot be resolved there and fail at
schema-generation time with an unhelpful Pydantic error.  Concrete annotations
keep the failure impossible rather than merely unlikely.

Explicitly out of scope: MQTT telemetry ingestion.  100 000 devices publishing
every 2 seconds is normal traffic, and applying a user-shaped limit to it would
drop legitimate telemetry.  Ingestion is bounded by the hand-off queue in
``workers/mqtt_consumer.py`` — backpressure, not rejection.
"""

from typing import Annotated, Any, Callable, Coroutine

from fastapi import Depends, Request

from app.api.middleware.request_context import client_ip
from app.core.config import RateLimitPolicy, Settings, get_settings
from app.domain.users.principal import Principal
from app.services.rate_limiter import RateLimiter


class RateLimitBuckets:
    LOGIN = "login"
    API = "api"
    WRITE = "write"
    EXPORT = "export"
    UPLOAD = "upload"
    WEBSOCKET = "ws"


def _policy_for(bucket: str, settings: Settings) -> RateLimitPolicy:
    return {
        RateLimitBuckets.LOGIN: settings.rate_limit_login,
        RateLimitBuckets.API: settings.rate_limit_api,
        RateLimitBuckets.WRITE: settings.rate_limit_write,
        RateLimitBuckets.EXPORT: settings.rate_limit_export,
        RateLimitBuckets.UPLOAD: settings.rate_limit_upload,
        RateLimitBuckets.WEBSOCKET: settings.rate_limit_websocket,
    }[bucket]


def _limiter(request: Request) -> RateLimiter:
    """Read the process-wide limiter off ``app.state``.

    Not imported from ``api.dependencies`` to keep this module's import graph
    one-directional: routes import both, and middleware importing the dependency
    module (which imports every service) would make the layering harder to
    reason about for no gain.
    """
    return request.app.state.rate_limiter


def _settings_dep() -> Settings:
    return get_settings()


def ip_rate_limit(bucket: str) -> Callable[..., Coroutine[Any, Any, None]]:
    """Limit by client IP — for endpoints reached *before* authentication.

    Login is the only such endpoint, and the key must be the IP precisely
    because the caller has not proven an identity yet.  See ``client_ip`` for the
    proxy-header caveat that makes this trustworthy only behind a proxy that
    overwrites ``X-Forwarded-For``.
    """

    async def dependency(
        request: Request,
        limiter: Annotated[RateLimiter, Depends(_limiter)],
        settings: Annotated[Settings, Depends(_settings_dep)],
    ) -> None:
        await limiter.enforce(bucket, client_ip(request), _policy_for(bucket, settings))

    return dependency


def user_rate_limit(
    bucket: str, *, cost: int = 1
) -> Callable[..., Coroutine[Any, Any, None]]:
    """Limit by authenticated user id.

    ``cost`` lets one endpoint consume several slots from a shared budget, so a
    single policy can express "100 cheap calls or 20 expensive ones" without
    inventing a second bucket for every variation.
    """
    # Imported inside the factory only to keep module-level import order simple;
    # the reference is resolved once, at router construction, not per request.
    from app.api.dependencies import get_principal

    async def dependency(
        principal: Annotated[Principal, Depends(get_principal)],
        limiter: Annotated[RateLimiter, Depends(_limiter)],
        settings: Annotated[Settings, Depends(_settings_dep)],
    ) -> None:
        identity = str(principal.user_id or "system")
        await limiter.enforce(
            bucket, identity, _policy_for(bucket, settings), cost=cost
        )

    return dependency
