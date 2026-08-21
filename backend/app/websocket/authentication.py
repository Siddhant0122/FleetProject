"""WebSocket handshake authentication.

Why the token is in the query string
-----------------------------------
The browser ``WebSocket`` constructor accepts a URL and a subprotocol list —
that is all.  There is no way to set an ``Authorization`` header on the upgrade
request.  The realistic options are:

1. **Token in the query string** (chosen).  Works everywhere, no extra round
   trip.
2. Token in a cookie.  Requires a cookie-based session, which brings CSRF
   surface to the whole API and cross-site cookie problems for a separately
   hosted frontend.
3. Token smuggled in ``Sec-WebSocket-Protocol``.  Works, but abuses a
   negotiation header and confuses proxies.
4. Connect unauthenticated, then send the token as the first frame.  Means
   accepting sockets before authenticating them, so an unauthenticated client
   can hold connections open — a cheap resource-exhaustion vector.

The real cost of (1) is that URLs get logged.  Mitigated by: short token TTL
(60 min), the token never appearing in a Referer (it is not a navigation), and
the access log for ``/ws/live`` recording the path only, not the query string.
For a production deployment the note that matters is to ensure the reverse proxy
does not log query strings for this path — it is called out in the README's
deployment section.

Close codes (4000-4999 is the application-defined range):

* ``4401`` — authentication failed.  The client must **not** retry; it should
  clear its session and re-login.  Retrying a bad token forever is how a client
  turns an expired session into a hot loop.
* ``4403`` — authenticated, but the requested scope is not allowed.
* ``4429`` — too many handshake attempts.  Retry after a backoff.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from fastapi import WebSocket
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.exceptions import AppError, AuthenticationError
from app.core.logging import bind_log_context, get_logger
from app.core.security import JwtTokenService
from app.domain.organizations.tenant import TenantScope
from app.domain.users.principal import Principal
from app.domain.users.roles import Role
from app.repositories.user_repository import UserRepository

logger = get_logger(__name__)

WS_CLOSE_AUTH_FAILED = 4401
WS_CLOSE_FORBIDDEN = 4403
WS_CLOSE_RATE_LIMITED = 4429
WS_CLOSE_SERVER_SHUTDOWN = 4503


@dataclass(frozen=True, slots=True)
class WebSocketSession:
    principal: Principal
    scope: TenantScope
    #: ``None`` for a super admin watching every organization.
    channel_organization_id: uuid.UUID | None

    @property
    def scope_label(self) -> str:
        return "all" if self.channel_organization_id is None else "organization"


class WebSocketAuthError(Exception):
    """Carries the close code to use."""

    def __init__(self, code: int, reason: str) -> None:
        self.code = code
        self.reason = reason
        super().__init__(reason)


async def authenticate_websocket(
    *,
    token: str | None,
    requested_organization_id: uuid.UUID | None,
    session: AsyncSession,
    settings: Settings,
) -> WebSocketSession:
    """Verify the handshake token and resolve the socket's tenant scope.

    The same rules as the REST path, deliberately: the token is decoded, the
    user row is re-read (so a deactivated account cannot keep a socket alive),
    and the tenant scope comes from the token — never from
    ``requested_organization_id``, which can only *narrow* it.
    """
    if not token:
        raise WebSocketAuthError(WS_CLOSE_AUTH_FAILED, "missing token")

    tokens = JwtTokenService(settings)
    try:
        claims = tokens.decode(token)
    except AppError as exc:
        raise WebSocketAuthError(WS_CLOSE_AUTH_FAILED, exc.message) from exc

    users = UserRepository(session)
    user = await users.get_by_id(claims.user_id)
    if user is None or not user.is_active:
        raise WebSocketAuthError(WS_CLOSE_AUTH_FAILED, "account is not active")

    # A token whose claims no longer match the account (the user was moved
    # between organizations, or their role changed) must not open a socket: the
    # stale org claim would be a live cross-tenant subscription for the rest of
    # the token's lifetime.
    if user.role != claims.role.value or user.organization_id != claims.organization_id:
        raise WebSocketAuthError(WS_CLOSE_AUTH_FAILED, "session is no longer valid")

    if user.organization_id is not None:
        organization = user.organization
        if organization is None or not organization.is_active:
            raise WebSocketAuthError(WS_CLOSE_AUTH_FAILED, "organization is not active")

    principal = Principal(
        user_id=user.id,
        role=Role(user.role),
        organization_id=user.organization_id,
        email=user.email,
    )
    scope = TenantScope.from_principal(principal)

    # Narrowing only.  For an org user this either matches their own tenant (a
    # no-op) or raises; there is no input that widens the subscription.
    if requested_organization_id is not None:
        try:
            scope = scope.narrow_to(requested_organization_id)
        except AppError as exc:
            raise WebSocketAuthError(
                WS_CLOSE_FORBIDDEN, "not permitted for that organization"
            ) from exc

    bind_log_context(
        user_id=str(principal.user_id),
        organization_id=(
            str(scope.organization_id) if scope.organization_id else None
        ),
        role=principal.role.value,
    )

    return WebSocketSession(
        principal=principal,
        scope=scope,
        # None here means "all organizations", which the manager turns into a
        # pattern subscription.  Only reachable for a super admin, because
        # TenantScope.from_principal never yields an unrestricted scope for
        # anyone else.
        channel_organization_id=scope.organization_id,
    )


async def reject(websocket: WebSocket, error: WebSocketAuthError) -> None:
    """Close a socket that failed the handshake.

    The socket is accepted first, then closed with the application code, because
    a bare HTTP rejection surfaces in the browser only as a generic "connection
    failed" — the client cannot see the reason and therefore cannot know whether
    retrying is pointless.  Accepting and then closing with 4401 lets the client
    distinguish "your token is bad, stop retrying" from a network blip.
    """
    logger.info(
        "websocket handshake rejected",
        extra={"ws_close_code": error.code, "ws_close_reason": error.reason},
    )
    try:
        await websocket.accept()
        await websocket.close(code=error.code, reason=error.reason)
    except Exception:  # noqa: BLE001 - client may already be gone
        pass
