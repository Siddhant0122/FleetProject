"""Alert email delivery worker.

Consumes the Redis Stream that ``EmailQueue`` produces to.  A Stream with a
consumer group gives three properties an email queue actually needs:

* **Durability** — a message stays pending until explicitly ``XACK``-ed, so a
  worker that crashes mid-send does not lose the job.
* **Shared consumption** — several workers in a group split the stream with no
  coordination and no duplicate sends.
* **Recovery** — ``XAUTOCLAIM`` reclaims messages left pending by a worker that
  died, so a container restart cannot strand a job forever.

Retry policy: bounded attempts with exponential backoff, and a permanent/transient
distinction. Retrying a rejected recipient or bad SMTP credentials can never
succeed and would hold up every job behind it, so those are terminal on the first
attempt. After ``MAX_ATTEMPTS`` the message is acknowledged and the alert row is
marked FAILED with the error — a poison message must not block the queue, and the
alert row is where the failure stays visible.

The alert row is the durable record throughout: PENDING -> SENT / FAILED. Even if
the stream is trimmed, an operator can still see what was and was not delivered.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from redis.asyncio.client import Redis
from redis.exceptions import RedisError

from app.core.config import Settings
from app.core.database import session_scope
from app.core.logging import get_logger, log_context
from app.core.redis import RedisKeys
from app.domain.alerts.types import AlertDeliveryStatus
from app.repositories.alert_repository import AlertRepository
from app.services.email.service import EmailJob, EmailQueue, EmailService

logger = get_logger(__name__)

MAX_ATTEMPTS = 5
#: Backoff between attempts, in seconds, indexed by attempt number.
BACKOFF_SECONDS = (2, 10, 30, 120)
#: How long to block on XREADGROUP.  Long enough that an idle worker is nearly
#: free; short enough that shutdown is responsive.
READ_BLOCK_MS = 5000
#: Reclaim messages pending longer than this from a presumed-dead worker.
CLAIM_IDLE_MS = 60_000


class EmailWorker:
    def __init__(
        self,
        *,
        redis: Redis,
        email_service: EmailService,
        settings: Settings,
        consumer_name: str,
    ) -> None:
        self._redis = redis
        self._email = email_service
        self._settings = settings
        # Must be unique per worker: the consumer name is how Redis tracks which
        # messages are pending for whom.  Two workers sharing a name would each
        # see the other's pending entries as their own.
        self._consumer = consumer_name
        self._queue = EmailQueue(redis)
        self._running = False
        self._task: asyncio.Task | None = None
        #: Whether the stream consumer group has been confirmed to exist.
        self._group_ready = False
        self.sent = 0
        self.failed = 0

    async def start(self) -> None:
        """Start the worker.

        Deliberately does NOT require Redis to be reachable. Group creation is
        attempted inside the run loop instead, so an unreachable Redis pauses
        email delivery rather than preventing the application from starting.
        """
        self._group_ready = False
        self._running = True
        self._task = asyncio.create_task(self._run(), name="email-worker")
        logger.info("email worker started", extra={"consumer": self._consumer})

    async def stop(self) -> None:
        self._running = False
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        logger.info(
            "email worker stopped",
            extra={"emails_sent": self.sent, "emails_failed": self.failed},
        )

    # ------------------------------------------------------------------ #
    async def _run(self) -> None:
        while self._running:
            try:
                # Retried every pass until it succeeds: on a fresh deployment
                # Redis may come up after the API, and during an outage this is
                # what lets the worker resume on its own.
                if not self._group_ready:
                    self._group_ready = await self._queue.ensure_consumer_group()
                    if not self._group_ready:
                        await asyncio.sleep(5)
                        continue
                await self._reclaim_stale()
                await self._consume_batch()
            except asyncio.CancelledError:
                raise
            except RedisError as exc:
                # Redis down: back off and retry.  Jobs stay in the stream (or,
                # if Redis is truly gone, the alert rows stay PENDING), so
                # nothing is lost by waiting.
                logger.error(
                    "email worker: redis unavailable", extra={"error": str(exc)}
                )
                self._group_ready = False
                await asyncio.sleep(5)
            except Exception as exc:  # noqa: BLE001 - the loop must not die
                logger.error("email worker loop error", exc_info=exc)
                await asyncio.sleep(1)

    async def _consume_batch(self) -> None:
        response = await self._redis.xreadgroup(
            groupname=RedisKeys.EMAIL_GROUP,
            consumername=self._consumer,
            streams={RedisKeys.EMAIL_STREAM: ">"},
            count=10,
            block=READ_BLOCK_MS,
        )
        if not response:
            return
        for _stream, entries in response:
            for message_id, fields in entries:
                await self._handle(message_id, fields)

    async def _reclaim_stale(self) -> None:
        """Take over messages a dead worker left pending.

        Without this, a job read by a worker that then crashed stays in that
        worker's pending-entries list forever and the email is never sent — the
        exact failure a durable queue is supposed to prevent.
        """
        try:
            _cursor, entries, _deleted = await self._redis.xautoclaim(
                name=RedisKeys.EMAIL_STREAM,
                groupname=RedisKeys.EMAIL_GROUP,
                consumername=self._consumer,
                min_idle_time=CLAIM_IDLE_MS,
                count=10,
            )
        except RedisError:
            return
        for message_id, fields in entries or []:
            if fields:
                logger.info(
                    "reclaimed a stale email job",
                    extra={"stream_message_id": message_id},
                )
                await self._handle(message_id, fields)
            else:
                # Tombstone: the entry was trimmed out from under the group.
                # Acknowledge so it stops being reclaimed on every pass.
                await self._ack(message_id)

    # ------------------------------------------------------------------ #
    async def _handle(self, message_id: str, fields: dict) -> None:
        try:
            job = EmailJob.from_fields(fields)
        except (KeyError, ValueError) as exc:
            # Unparseable entry: acknowledge and move on.  Leaving it pending
            # would make it a poison message that blocks reclaim passes forever.
            logger.error(
                "discarding malformed email job",
                extra={"stream_message_id": message_id, "error": str(exc)},
            )
            await self._ack(message_id)
            return

        with log_context(
            alert_id=str(job.alert_id), organization_id=str(job.organization_id)
        ):
            for attempt in range(1, MAX_ATTEMPTS + 1):
                try:
                    await self._email.send(job)
                    await self._record(job, AlertDeliveryStatus.SENT, None)
                    await self._ack(message_id)
                    self.sent += 1
                    logger.info(
                        "alert email sent",
                        extra={
                            "recipient_count": len(job.recipients),
                            "attempt": attempt,
                        },
                    )
                    return

                except Exception as exc:  # noqa: BLE001
                    permanent = EmailService.is_permanent(exc)
                    is_last = attempt >= MAX_ATTEMPTS or permanent
                    logger.warning(
                        "alert email delivery failed",
                        extra={
                            "attempt": attempt,
                            "permanent": permanent,
                            "will_retry": not is_last,
                            "error": str(exc),
                        },
                    )
                    if is_last:
                        await self._record(job, AlertDeliveryStatus.FAILED, str(exc))
                        # Acknowledge even on final failure: an unacked poison
                        # message is reclaimed forever and starves the queue.
                        # The alert row carries the failure, which is where an
                        # operator will look.
                        await self._ack(message_id)
                        self.failed += 1
                        return
                    await asyncio.sleep(
                        BACKOFF_SECONDS[min(attempt - 1, len(BACKOFF_SECONDS) - 1)]
                    )

    async def _record(
        self, job: EmailJob, status: AlertDeliveryStatus, error: str | None
    ) -> None:
        """Write the delivery outcome onto the alert row.

        Its own short transaction, separate from the one that created the alert:
        that one committed long ago, and the two must not be coupled — a
        database hiccup while recording an outcome should not be able to affect
        anything else.
        """
        try:
            async with session_scope() as session:
                alerts = AlertRepository(session)
                await alerts.mark_delivery_result(
                    job.alert_id,
                    status=status,
                    delivered_at=(
                        datetime.now(timezone.utc)
                        if status is AlertDeliveryStatus.SENT
                        else None
                    ),
                    error=error,
                )
        except Exception as exc:  # noqa: BLE001
            # The email itself may well have been delivered.  Log loudly and
            # move on rather than retrying the send, which would risk a
            # duplicate email to fix a bookkeeping error.
            logger.error(
                "failed to record email delivery outcome", exc_info=exc
            )

    async def _ack(self, message_id: str) -> None:
        try:
            await self._redis.xack(
                RedisKeys.EMAIL_STREAM, RedisKeys.EMAIL_GROUP, message_id
            )
        except RedisError as exc:
            logger.warning(
                "failed to ack email job; it will be reclaimed later",
                extra={"stream_message_id": message_id, "error": str(exc)},
            )
