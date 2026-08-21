"""The ``/ws/live`` endpoint.

Connection lifecycle, in order:

  1. rate-limit the handshake (before any work, keyed by IP)
  2. authenticate the JWT from the query string
  3. resolve the tenant scope
  4. accept the socket
  5. join (or create) the tenant's Redis subscription group
  6. run two tasks concurrently: sender (queue -> socket) and receiver
     (socket -> ping handling / disconnect detection)
  7. on exit, deregister and tear down the group if it was the last member

Steps 6 and 7 are the parts that are easy to get wrong.  A single loop that
awaits ``receive`` cannot also push events, and a single loop that awaits ``send``
cannot notice a client that vanished without a close frame.  Two tasks with a
``FIRST_COMPLETED`` wait handles both, and the ``finally`` block guarantees the
subscription is released on *every* exit path — clean close, network drop,
server shutdown, or an exception in either task.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Query, WebSocket, WebSocketDisconnect

from app.core.config import get_settings
from app.core.database import session_scope
from app.core.logging import get_logger, log_context
from app.services.rate_limiter import RateLimiter
from app.websocket.authentication import (
    WS_CLOSE_RATE_LIMITED,
    WS_CLOSE_SERVER_SHUTDOWN,
    WebSocketAuthError,
    authenticate_websocket,
    reject,
)
from app.websocket.manager import ClientConnection, ConnectionManager

logger = get_logger(__name__)
router = APIRouter()

#: Client is expected to ping every ~25 s.  Three missed pings and we assume the
#: socket is dead — a TCP connection to a laptop that went to sleep can stay
#: "open" for many minutes, holding a Redis subscription and a queue for nobody.
CLIENT_IDLE_TIMEOUT_SECONDS = 90.0


@router.websocket("/ws/live")
async def live_telemetry(
    websocket: WebSocket,
    token: Annotated[
        str | None,
        Query(description="JWT access token (browsers cannot set headers on a WS upgrade)."),
    ] = None,
    organization_id: Annotated[
        uuid.UUID | None,
        Query(description="Super admins only: watch a single organization."),
    ] = None,
) -> None:
    settings = get_settings()
    manager: ConnectionManager = websocket.app.state.connection_manager
    limiter: RateLimiter = websocket.app.state.rate_limiter

    # (1) Handshake rate limit, keyed by IP because the caller is not yet
    # authenticated.  Without it, an attacker can force unlimited JWT
    # verifications and database lookups just by reconnecting in a loop.
    client_host = websocket.client.host if websocket.client else "unknown"
    result = await limiter.check(
        "ws", client_host, settings.rate_limit_websocket
    )
    if not result.allowed:
        await reject(
            websocket,
            WebSocketAuthError(WS_CLOSE_RATE_LIMITED, "too many connection attempts"),
        )
        return

    # (2)/(3) Authenticate.  A short-lived session is used and released before
    # the socket is accepted: holding a database connection for the lifetime of
    # a WebSocket would tie up one pool slot per connected dashboard, and the
    # socket needs no database access once it is running.
    try:
        async with session_scope() as session:
            ws_session = await authenticate_websocket(
                token=token,
                requested_organization_id=organization_id,
                session=session,
                settings=settings,
            )
    except WebSocketAuthError as exc:
        await reject(websocket, exc)
        return

    # (4) Accept.
    await websocket.accept()
    connection: ClientConnection | None = None

    with log_context(
        user_id=str(ws_session.principal.user_id),
        organization_id=(
            str(ws_session.channel_organization_id)
            if ws_session.channel_organization_id
            else None
        ),
    ):
        try:
            # (5) Join the tenant's subscription group.
            connection = await manager.connect(ws_session.channel_organization_id)

            await _send(
                websocket,
                {
                    "type": "connected",
                    "organization_id": (
                        str(ws_session.channel_organization_id)
                        if ws_session.channel_organization_id
                        else None
                    ),
                    "scope": ws_session.scope_label,
                    "server_time": _now(),
                },
            )

            # (6) Sender and receiver run concurrently; whichever finishes first
            # ends the connection.
            sender = asyncio.create_task(
                _sender_loop(websocket, connection), name="ws-sender"
            )
            receiver = asyncio.create_task(
                _receiver_loop(websocket), name="ws-receiver"
            )
            done, pending = await asyncio.wait(
                {sender, receiver}, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            # Await the cancelled tasks so their cleanup runs and any exception
            # is retrieved — otherwise asyncio logs "Task exception was never
            # retrieved" noise on every disconnect.
            await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                exc = task.exception()
                if exc is not None and not isinstance(exc, WebSocketDisconnect):
                    logger.warning(
                        "websocket task ended with an error",
                        extra={"error": str(exc)},
                    )

        except WebSocketDisconnect:
            pass  # ordinary client close
        except asyncio.CancelledError:
            # Server shutting down: tell the client so it reconnects instead of
            # sitting on a dead socket until its heartbeat times out.
            try:
                await websocket.close(
                    code=WS_CLOSE_SERVER_SHUTDOWN, reason="server shutting down"
                )
            except Exception:  # noqa: BLE001
                pass
            raise
        except Exception as exc:  # noqa: BLE001
            logger.error("websocket handler failed", exc_info=exc)
        finally:
            # (7) Always release the subscription.  This is the line that
            # prevents a leaked Redis connection per disconnected dashboard.
            if connection is not None:
                await manager.disconnect(connection)


# --------------------------------------------------------------------------- #
async def _sender_loop(websocket: WebSocket, connection: ClientConnection) -> None:
    """Drain this socket's queue to the wire.

    Awaiting the send here is exactly right: backpressure from a slow client
    slows *this* loop, and its queue absorbs the difference until it overflows
    and starts dropping — which is per-socket and therefore harmless to everyone
    else.
    """
    while True:
        try:
            payload = await asyncio.wait_for(
                connection.queue.get(), timeout=30.0
            )
        except asyncio.TimeoutError:
            # No traffic.  Send a keepalive so an idle socket through a proxy
            # with a 60 s idle timeout is not silently dropped.
            await _send(websocket, {"type": "pong", "server_time": _now()})
            continue
        await _send(websocket, payload)
        connection.delivered_messages += 1


async def _receiver_loop(websocket: WebSocket) -> None:
    """Read from the client.

    The protocol is deliberately almost empty — the client may send ``ping`` and
    nothing else.  A WebSocket is a *bidirectional* channel, and it is tempting
    to accept commands on it; that would mean a second, parallel authorization
    surface with no HTTP status codes and no request logging.  All mutations stay
    on REST, where the authorization dependencies live.

    Its real job is disconnect detection: an ``await receive`` is the only way to
    notice a client that vanished, and the idle timeout reclaims sockets whose
    TCP connection is still nominally open.
    """
    while True:
        try:
            raw = await asyncio.wait_for(
                websocket.receive_text(), timeout=CLIENT_IDLE_TIMEOUT_SECONDS
            )
        except asyncio.TimeoutError:
            logger.info("websocket idle timeout; closing")
            await websocket.close(code=1000, reason="idle timeout")
            return

        try:
            message = json.loads(raw)
        except (TypeError, ValueError):
            await _send(
                websocket,
                {"type": "error", "code": "bad_message", "message": "expected JSON"},
            )
            continue

        if isinstance(message, dict) and message.get("type") == "ping":
            await _send(websocket, {"type": "pong", "server_time": _now()})
        else:
            await _send(
                websocket,
                {
                    "type": "error",
                    "code": "unsupported",
                    "message": "only {\"type\":\"ping\"} is accepted; use the REST API for actions",
                },
            )


async def _send(websocket: WebSocket, payload: dict) -> None:
    await websocket.send_text(json.dumps(payload, default=str))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
