"""Email queueing and sending.

Two responsibilities, deliberately split (Single Responsibility):

* ``EmailQueue``   — hands a job to the background worker.  Called from request
  and ingestion paths.  Must be fast and must never fail the caller.
* ``EmailService`` — takes a rendered message and a provider and delivers it,
  applying retry classification.  Called only by the worker.

Why a Redis **Stream** and not Pub/Sub
--------------------------------------
This is the counterpart to the live-telemetry decision in ``live_bus.py`` and
the contrast is the point.  A lost position update is invisible (the next one
arrives in 2 seconds).  A lost deviation alert is a customer not being told
their truck left its route.  Streams give us what that requires:

* messages persist until acknowledged, so a worker crash mid-send does not lose
  the job;
* a consumer group lets several workers share the queue without coordination and
  without duplicating work;
* ``XAUTOCLAIM`` reclaims messages left pending by a dead worker, so a job
  cannot be stranded by a container restart.

Pub/Sub has none of those: a message published while no worker is connected is
simply gone.

Why not FastAPI ``BackgroundTasks``
-----------------------------------
``BackgroundTasks`` runs after the response *in the same process*.  A deploy or
crash between response and execution silently drops the work, and the task
competes with request handling for the event loop.  For email that is the wrong
trade — hence a durable queue and a separate worker.  ``BackgroundTasks`` is
still the right tool for genuinely fire-and-forget, loss-tolerant work, and it is
used for exactly that (a cache invalidation) elsewhere.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from typing import Any

from redis.asyncio.client import Redis
from redis.exceptions import RedisError, ResponseError

from app.core.config import Settings
from app.core.exceptions import EmailDeliveryError
from app.core.logging import get_logger
from app.core.redis import RedisKeys
from app.services.email.provider import EmailAddress, EmailProvider, OutboundEmail

logger = get_logger(__name__)

#: Cap the stream so a sustained outage cannot exhaust Redis memory.  Old
#: entries are trimmed; alert rows in PostgreSQL remain the durable record, and
#: their delivery_status shows what never went out.
EMAIL_STREAM_MAXLEN = 10_000


@dataclass(frozen=True, slots=True)
class EmailJob:
    """What the worker needs to send one alert email."""

    alert_id: uuid.UUID
    organization_id: uuid.UUID
    recipients: list[str]
    subject: str
    text_body: str
    html_body: str | None

    def to_fields(self) -> dict[str, str]:
        return {
            "alert_id": str(self.alert_id),
            "organization_id": str(self.organization_id),
            "recipients": json.dumps(self.recipients),
            "subject": self.subject,
            "text_body": self.text_body,
            "html_body": self.html_body or "",
        }

    @classmethod
    def from_fields(cls, fields: dict[str, Any]) -> "EmailJob":
        return cls(
            alert_id=uuid.UUID(fields["alert_id"]),
            organization_id=uuid.UUID(fields["organization_id"]),
            recipients=json.loads(fields["recipients"]),
            subject=fields["subject"],
            text_body=fields["text_body"],
            html_body=fields.get("html_body") or None,
        )


class EmailQueue:
    """Producer side.  Enqueue and return; never block the caller."""

    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    async def enqueue(self, job: EmailJob) -> str | None:
        """Add a job to the stream.  Returns the stream id, or ``None`` on failure.

        Returning ``None`` rather than raising is intentional: the alert row is
        already committed and visible in the dashboard.  Failing the telemetry
        transaction because Redis is unreachable would trade a missing email for
        missing telemetry — strictly worse.  The alert's ``delivery_status``
        stays PENDING, which is the honest record of what happened.
        """
        try:
            return await self._redis.xadd(
                RedisKeys.EMAIL_STREAM,
                job.to_fields(),
                maxlen=EMAIL_STREAM_MAXLEN,
                approximate=True,  # ~MAXLEN: far cheaper, trims per radix node
            )
        except RedisError as exc:
            logger.error(
                "failed to enqueue alert email",
                extra={"alert_id": str(job.alert_id), "error": str(exc)},
            )
            return None

    async def ensure_consumer_group(self) -> bool:
        """Create the consumer group idempotently.  Returns whether it is ready.

        ``MKSTREAM`` so the group can be created before any message exists,
        which is the normal case on a fresh deployment.  ``BUSYGROUP`` means a
        previous boot already created it — expected, not an error.

        A connection failure returns ``False`` rather than raising. This is
        load-bearing: every other Redis touchpoint in the application degrades
        rather than failing, and when this one raised it propagated out of the
        FastAPI lifespan and **prevented the whole API from starting** if Redis
        was unreachable — turning a "live map stops updating" degradation into a
        total outage. The worker retries in its own loop.
        """
        try:
            await self._redis.xgroup_create(
                RedisKeys.EMAIL_STREAM,
                RedisKeys.EMAIL_GROUP,
                id="0",
                mkstream=True,
            )
            logger.info("created email consumer group")
            return True
        except ResponseError as exc:
            if "BUSYGROUP" in str(exc):
                return True  # already created by a previous boot
            logger.error(
                "unexpected error creating the email consumer group",
                extra={"error": str(exc)},
            )
            return False
        except RedisError as exc:
            logger.error(
                "redis unavailable; email delivery is paused until it recovers",
                extra={"error": str(exc)},
            )
            return False


class EmailService:
    """Consumer side: render-agnostic delivery with retry classification."""

    def __init__(self, provider: EmailProvider, settings: Settings) -> None:
        self._provider = provider
        self._sender = EmailAddress(
            address=settings.EMAIL_FROM, name=settings.EMAIL_FROM_NAME
        )

    async def send(self, job: EmailJob) -> None:
        """Deliver one job.  Raises ``EmailDeliveryError`` to request a retry."""
        if not job.recipients:
            # No opted-in recipients.  Not a failure — the alert is still
            # recorded in-app; the caller marks it NOT_APPLICABLE.
            return

        message = OutboundEmail(
            to=[EmailAddress(address=address) for address in job.recipients],
            subject=job.subject,
            text_body=job.text_body,
            html_body=job.html_body,
        )
        await self._provider.send(message, self._sender)

    @staticmethod
    def is_permanent(error: Exception) -> bool:
        """Should the worker stop retrying?

        Retrying a rejected recipient or bad credentials cannot succeed and
        would hold up every job behind it, so those are terminal.  Everything
        else (timeouts, connection refused, 4xx greylisting) is transient.
        """
        if isinstance(error, EmailDeliveryError):
            return bool(error.details.get("permanent"))
        return False

    async def provider_healthy(self) -> bool:
        return await self._provider.healthy()
