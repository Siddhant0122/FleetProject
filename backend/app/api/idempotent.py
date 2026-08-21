"""Route-level helper for ``Idempotency-Key`` handling.

Ordering is the whole point
---------------------------
The stored response must only be recorded **after** the transaction that
produced it has committed.  Storing it inline would create a real failure: the
handler succeeds, we store the response, the commit then fails, and the client's
retry is served a cached "201 Created" for a trip that does not exist.

FastAPI's ``BackgroundTasks`` run after the response is sent, and the database
session's commit happens in dependency teardown — which is before the response
is sent.  So scheduling ``complete`` as a background task gives exactly the
ordering we need: commit -> respond -> record.

The narrow race this leaves: a retry arriving between the commit and the
background task returns 409 "an identical request is being processed", because
the reservation is still marked in-progress.  That is a correct and honest answer
for a request that genuinely is still finishing, and the client's next retry
gets the replay.
"""

from __future__ import annotations

from typing import Any

from fastapi import BackgroundTasks
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.core.logging import get_logger
from app.services.idempotency import IdempotencyStore

logger = get_logger(__name__)


class IdempotentWrite:
    """Scoped guard around one idempotent write.

    Usage::

        guard = IdempotentWrite(store, scope="trip:start", key=key, payload=body)
        replay = await guard.check()
        if replay is not None:
            return replay
        result = await do_the_work()
        guard.schedule_store(background, status_code=201, model=result)
        return result

    Keys are namespaced per *user* as well as per operation, so one tenant can
    neither collide with nor probe another's keys by guessing a UUID.
    """

    def __init__(
        self,
        store: IdempotencyStore,
        *,
        scope: str,
        key: str | None,
        user_id: str,
        payload: Any,
    ) -> None:
        self._store = store
        self._scope = f"{scope}:{user_id}"
        self._key = key
        self._fingerprint = IdempotencyStore.fingerprint(payload)

    @property
    def enabled(self) -> bool:
        return self._key is not None

    async def check(self) -> JSONResponse | None:
        """Reserve the key, or return the response to replay."""
        if self._key is None:
            return None
        replay = await self._store.reserve(
            self._scope, self._key, request_fingerprint=self._fingerprint
        )
        if replay is None:
            return None
        logger.info(
            "replaying idempotent response",
            extra={"idempotency_scope": self._scope, "status_code": replay.status_code},
        )
        return JSONResponse(status_code=replay.status_code, content=replay.body)

    def schedule_store(
        self, background: BackgroundTasks, *, status_code: int, model: BaseModel
    ) -> None:
        """Persist the response after commit (see the module docstring)."""
        if self._key is None:
            return
        background.add_task(
            self._store.complete,
            self._scope,
            self._key,
            request_fingerprint=self._fingerprint,
            status_code=status_code,
            # mode="json" so UUIDs and datetimes are already serialisable; the
            # stored body is replayed verbatim as JSON.
            body=model.model_dump(mode="json"),
        )

    async def release(self) -> None:
        """Drop the reservation after a failure.

        Without this, a request that failed would hold the key for the full TTL
        and the client's legitimate retry would be told "in progress" for hours.
        """
        if self._key is None:
            return
        await self._store.release(self._scope, self._key)
