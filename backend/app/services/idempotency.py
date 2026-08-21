"""Idempotency for retried write requests.

Which operations need this, and why each needs a different mechanism
-------------------------------------------------------------------
"Idempotent" is not one problem, so it does not get one solution:

======================  ===============================================
Operation               Mechanism
======================  ===============================================
Stop trip               *Naturally* idempotent via compare-and-set on
                        the status column.  A second stop finds the trip
                        already COMPLETED and returns it unchanged.  No
                        key needed — the database row is the state.
Start trip              *Structurally* idempotent via the partial unique
                        index: a duplicate start cannot create a second
                        active trip.  An ``Idempotency-Key`` is still
                        honoured so a client whose response was lost gets
                        the original 201 instead of a 409 it must
                        interpret.
Telemetry processing    Unique index on ``(trip_id, message_id)`` with
                        ``ON CONFLICT DO NOTHING``.  MQTT QoS 1 is
                        at-least-once, so this is the common case, not an
                        edge case.
Route upload            This module.  Uploading a KML twice would create
                        two identical routes, and nothing in the schema
                        forbids that (nor should it — a fleet may
                        legitimately have two similar routes).
Alert email             Redis stream message id + the deviation-episode
                        model: one email per episode, not per reading.
======================  ===============================================

So this module covers the case the database cannot: **an HTTP retry of a
non-idempotent create**.  It stores the first response under the client's
``Idempotency-Key`` and replays it.

The two-phase protocol
----------------------
``SET key <IN_PROGRESS> NX EX ttl`` reserves the key. Only the winner executes.
A concurrent duplicate (double-clicked button, retrying proxy) sees IN_PROGRESS
and gets 409 rather than executing the work twice.  On completion the winner
overwrites the key with the serialised response; later retries replay it.

The stored record includes a hash of the request body.  Reusing one key with a
*different* body is a client bug that would otherwise return the wrong resource
— it is rejected with 409 rather than silently answered with someone else's
result.

Scope: keys are namespaced per user, so one tenant cannot collide with (or
probe) another's idempotency keys by guessing a UUID.

Failure mode: if Redis is down, ``reserve`` returns "proceed, unprotected" and
logs it.  Losing idempotency protection degrades a retry into a duplicate route;
refusing all writes because Redis is down is worse.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from redis.asyncio.client import Redis
from redis.exceptions import RedisError

from app.core.exceptions import IdempotencyConflictError, ResourceConflictError
from app.core.logging import get_logger
from app.core.redis import RedisKeys

logger = get_logger(__name__)

_IN_PROGRESS = "__in_progress__"
DEFAULT_TTL_SECONDS = 24 * 3600


@dataclass(frozen=True, slots=True)
class IdempotentReplay:
    """A previously-stored response for this key."""

    status_code: int
    body: dict[str, Any]


class IdempotencyStore:
    def __init__(self, redis: Redis, ttl_seconds: int = DEFAULT_TTL_SECONDS) -> None:
        self._redis = redis
        self._ttl = ttl_seconds

    @staticmethod
    def fingerprint(payload: Any) -> str:
        """Stable hash of a request body.

        ``sort_keys`` so that key order in the JSON does not change the
        fingerprint — the same logical request retried by a different client
        library must fingerprint identically.
        """
        canonical = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()

    async def reserve(
        self, scope: str, key: str, *, request_fingerprint: str
    ) -> IdempotentReplay | None:
        """Claim the key, or return the stored response to replay.

        Returns ``None`` if the caller should execute the operation.
        Raises ``ResourceConflictError`` if an identical request is in flight,
        or ``IdempotencyConflictError`` if the key was used with a different body.
        """
        redis_key = RedisKeys.idempotency(scope, key)
        record = json.dumps({"state": _IN_PROGRESS, "fingerprint": request_fingerprint})

        try:
            acquired = await self._redis.set(redis_key, record, nx=True, ex=self._ttl)
            if acquired:
                return None

            existing_raw = await self._redis.get(redis_key)
            if existing_raw is None:
                # Expired between SET NX and GET.  Race is harmless: proceed
                # unprotected rather than failing a legitimate request.
                return None

            existing = json.loads(existing_raw)
            if existing.get("fingerprint") != request_fingerprint:
                raise IdempotencyConflictError(
                    "This Idempotency-Key was already used with a different "
                    "request body."
                )
            if existing.get("state") == _IN_PROGRESS:
                raise ResourceConflictError(
                    "An identical request is currently being processed. "
                    "Retry shortly."
                )
            return IdempotentReplay(
                status_code=int(existing["status_code"]),
                body=existing["body"],
            )

        except RedisError as exc:
            logger.error(
                "idempotency store unavailable; proceeding without protection",
                extra={"idempotency_scope": scope, "error": str(exc)},
            )
            return None

    async def complete(
        self,
        scope: str,
        key: str,
        *,
        request_fingerprint: str,
        status_code: int,
        body: dict[str, Any],
    ) -> None:
        """Store the response so retries can replay it."""
        try:
            await self._redis.set(
                RedisKeys.idempotency(scope, key),
                json.dumps(
                    {
                        "state": "complete",
                        "fingerprint": request_fingerprint,
                        "status_code": status_code,
                        "body": body,
                    },
                    default=str,
                ),
                ex=self._ttl,
            )
        except RedisError as exc:
            logger.error(
                "failed to persist idempotent response",
                extra={"idempotency_scope": scope, "error": str(exc)},
            )

    async def release(self, scope: str, key: str) -> None:
        """Drop the reservation after a failure.

        Without this, a request that failed with a 500 would leave the key
        reserved for the full TTL and the client's legitimate retry would be
        told "in progress" for 24 hours.  Only the failure path calls this;
        successful responses stay stored.
        """
        try:
            await self._redis.delete(RedisKeys.idempotency(scope, key))
        except RedisError:
            pass
