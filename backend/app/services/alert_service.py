"""Alert creation, email deduplication and the deferred-effects contract.

Two-layer deduplication
-----------------------
The brief's requirement is "do not send hundreds of emails while a vehicle
remains outside the route".  Two independent mechanisms deliver that, and it is
worth being precise about which does what:

1. **Episode edges** (in ``DeviationService``).  An alert is raised only on the
   ON_ROUTE -> DEVIATED transition.  A vehicle parked 2 km off route publishing
   every 2 seconds crosses that edge once and therefore produces exactly one
   alert, indefinitely.  This is correctness — it comes from the state machine,
   not from throttling.

2. **A Redis cooldown per trip** (here).  Layer 1 is defeated by a vehicle
   oscillating across the threshold: GPS jitter at the boundary, or a genuine
   in-and-out weave, produces a real edge per crossing.  The cooldown caps email
   volume regardless of how the state moves.

Both are needed.  Layer 1 alone breaks on jitter; layer 2 alone would delay a
genuinely new deviation that happens to fall inside the window.

A suppressed alert is still **recorded** with ``delivery_status=SUPPRESSED``.
The event happened and the dashboard shows it; only the email was withheld.
Silently dropping it would make the dedup policy look like lost alerts.

Deferred effects (a lightweight transactional outbox)
----------------------------------------------------
This service never publishes to Redis and never enqueues email itself.  It
returns ``AlertEffects``, and the caller performs them **after the transaction
commits**.  The reason is a real bug this avoids: if the email were enqueued
inside the transaction and the transaction then rolled back, a worker would
dequeue a job referencing an ``alert_id`` that does not exist — and worse, the
customer would receive an email about a deviation the database never recorded.
Commit-then-publish means the only failure mode is a *missed* notification for a
recorded alert, which the PENDING delivery status makes visible and recoverable.

This is the poor man's outbox: it gets ordering right without a second table or
a polling loop.  The gap it leaves — a crash between commit and publish — is why
``delivery_status`` exists on the row, and a periodic sweeper over
``PENDING`` alerts older than N minutes is the natural next step if the
platform's SLA ever requires closing it.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from redis.asyncio.client import Redis
from redis.exceptions import RedisError

from app.core.config import Settings
from app.core.logging import get_logger
from app.core.redis import RedisKeys
from app.domain.alerts.types import AlertDeliveryStatus, AlertSeverity, AlertType
from app.models.alert import Alert
from app.models.route_deviation import RouteDeviation
from app.models.trip import Trip
from app.models.vehicle import Vehicle
from app.repositories.alert_repository import AlertRepository
from app.repositories.user_repository import UserRepository
from app.services.email.service import EmailJob
from app.services.email.templates import render_route_deviation_email

logger = get_logger(__name__)


@dataclass
class AlertEffects:
    """Side effects to perform *after* the transaction commits."""

    email_jobs: list[EmailJob] = field(default_factory=list)
    live_events: list[dict[str, Any]] = field(default_factory=list)

    def extend(self, other: "AlertEffects") -> None:
        self.email_jobs.extend(other.email_jobs)
        self.live_events.extend(other.live_events)

    @property
    def is_empty(self) -> bool:
        return not self.email_jobs and not self.live_events


class AlertService:
    def __init__(
        self,
        alerts: AlertRepository,
        users: UserRepository,
        redis: Redis,
        settings: Settings,
        dashboard_url: str | None = None,
    ) -> None:
        self._alerts = alerts
        self._users = users
        self._redis = redis
        self._settings = settings
        self._dashboard_url = dashboard_url

    async def raise_route_deviation(
        self,
        *,
        deviation: RouteDeviation,
        trip: Trip,
        vehicle: Vehicle,
        organization_name: str,
        now: datetime | None = None,
    ) -> tuple[Alert, AlertEffects]:
        """Record a deviation alert and prepare its notification effects."""
        now = now or datetime.now(timezone.utc)
        effects = AlertEffects()

        suppressed = not await self._claim_cooldown(trip.id)
        route_name = trip.planned_route.name if trip.planned_route else None

        alert = Alert(
            organization_id=trip.organization_id,
            alert_type=AlertType.ROUTE_DEVIATION.value,
            severity=AlertSeverity.WARNING.value,
            title=f"{vehicle.device_code} deviated from its planned route",
            message=(
                f"{vehicle.name} ({vehicle.device_code}) is "
                f"{deviation.detected_distance_meters:.0f} m from its planned route "
                f"(threshold {deviation.threshold_meters:.0f} m)."
            ),
            vehicle_id=vehicle.id,
            trip_id=trip.id,
            route_deviation_id=deviation.id,
            context={
                "distance_meters": round(deviation.detected_distance_meters, 1),
                "threshold_meters": deviation.threshold_meters,
                "latitude": deviation.detected_latitude,
                "longitude": deviation.detected_longitude,
                "route_name": route_name,
                "device_code": vehicle.device_code,
            },
            delivery_status=(
                AlertDeliveryStatus.SUPPRESSED.value
                if suppressed
                else AlertDeliveryStatus.PENDING.value
            ),
        )
        self._alerts.add(alert)
        await self._alerts.flush()  # need alert.id for the email job

        # The in-app notification is pushed regardless of the email cooldown:
        # the cooldown exists to protect inboxes, not to hide events from the
        # dashboard the operator is actively watching.
        effects.live_events.append(
            {
                "type": "alert",
                "organization_id": str(alert.organization_id),
                "alert_id": str(alert.id),
                "alert_type": alert.alert_type,
                "severity": alert.severity,
                "title": alert.title,
                "message": alert.message,
                "vehicle_id": str(vehicle.id),
                "trip_id": str(trip.id),
                "created_at": now.isoformat(),
            }
        )

        if suppressed:
            logger.info(
                "deviation alert email suppressed by cooldown",
                extra={
                    "alert_id": str(alert.id),
                    "trip_id": str(trip.id),
                    "cooldown_seconds": self._settings.DEVIATION_ALERT_COOLDOWN_SECONDS,
                },
            )
            return alert, effects

        recipients = await self._users.list_alert_recipients(trip.organization_id)
        addresses = [user.email for user in recipients]
        if not addresses:
            # Nobody opted in.  Honest terminal state, not a pending send that
            # will never happen.
            alert.delivery_status = AlertDeliveryStatus.NOT_APPLICABLE.value
            logger.info(
                "no alert recipients configured",
                extra={
                    "alert_id": str(alert.id),
                    "organization_id": str(trip.organization_id),
                },
            )
            return alert, effects

        message = render_route_deviation_email(
            recipients=[],  # addresses are attached by the worker
            organization_name=organization_name,
            vehicle_name=vehicle.name,
            vehicle_device_code=vehicle.device_code,
            route_name=route_name,
            distance_meters=deviation.detected_distance_meters,
            threshold_meters=deviation.threshold_meters,
            latitude=deviation.detected_latitude,
            longitude=deviation.detected_longitude,
            detected_at=deviation.detected_at,
            trip_id=str(trip.id),
            dashboard_url=self._dashboard_url,
        )
        effects.email_jobs.append(
            EmailJob(
                alert_id=alert.id,
                organization_id=trip.organization_id,
                recipients=addresses,
                subject=message.subject,
                text_body=message.text_body,
                html_body=message.html_body,
            )
        )
        logger.info(
            "deviation alert queued for email",
            extra={
                "alert_id": str(alert.id),
                "trip_id": str(trip.id),
                "recipient_count": len(addresses),
            },
        )
        return alert, effects

    async def record_route_return(
        self,
        *,
        trip: Trip,
        vehicle: Vehicle,
        deviation_id: uuid.UUID,
        now: datetime | None = None,
    ) -> tuple[Alert, AlertEffects]:
        """Record that a vehicle came back onto its route.

        In-app only — ``NOT_APPLICABLE`` delivery status, never an email.  "Your
        truck is back where it should be" does not warrant an inbox
        interruption, but it does belong in the timeline so the deviation
        episode reads as a closed loop rather than an unresolved warning.

        Clearing the cooldown here is the important part: it is what makes
        "returns to route -> deviates again -> new alert" work.  Without it, a
        second genuine deviation inside the cooldown window would be silently
        suppressed.
        """
        now = now or datetime.now(timezone.utc)
        await self._clear_cooldown(trip.id)

        alert = Alert(
            organization_id=trip.organization_id,
            alert_type=AlertType.ROUTE_RETURN.value,
            severity=AlertSeverity.INFO.value,
            title=f"{vehicle.device_code} returned to its planned route",
            message=f"{vehicle.name} ({vehicle.device_code}) is back on route.",
            vehicle_id=vehicle.id,
            trip_id=trip.id,
            route_deviation_id=deviation_id,
            context={"device_code": vehicle.device_code},
            delivery_status=AlertDeliveryStatus.NOT_APPLICABLE.value,
        )
        self._alerts.add(alert)
        await self._alerts.flush()

        effects = AlertEffects(
            live_events=[
                {
                    "type": "alert",
                    "organization_id": str(alert.organization_id),
                    "alert_id": str(alert.id),
                    "alert_type": alert.alert_type,
                    "severity": alert.severity,
                    "title": alert.title,
                    "message": alert.message,
                    "vehicle_id": str(vehicle.id),
                    "trip_id": str(trip.id),
                    "created_at": now.isoformat(),
                }
            ]
        )
        return alert, effects

    # ------------------------------------------------------------------ #
    # Cooldown (Redis)
    # ------------------------------------------------------------------ #
    async def _claim_cooldown(self, trip_id: uuid.UUID) -> bool:
        """``True`` if this caller won the right to email for this trip.

        ``SET NX EX`` is atomic, so two concurrent processors that both detect a
        deviation cannot both win — exactly one email goes out. A
        GET-then-SET would let both through.

        If Redis is unavailable we return ``True`` (send it). An extra email is a
        far better failure than a missed deviation alert, which is the entire
        point of the feature.
        """
        try:
            claimed = await self._redis.set(
                RedisKeys.deviation_cooldown(str(trip_id)),
                "1",
                nx=True,
                ex=self._settings.DEVIATION_ALERT_COOLDOWN_SECONDS,
            )
            return bool(claimed)
        except RedisError as exc:
            logger.error(
                "alert cooldown check failed; sending without dedup",
                extra={"trip_id": str(trip_id), "error": str(exc)},
            )
            return True

    async def _clear_cooldown(self, trip_id: uuid.UUID) -> None:
        try:
            await self._redis.delete(RedisKeys.deviation_cooldown(str(trip_id)))
        except RedisError as exc:
            logger.warning(
                "failed to clear alert cooldown",
                extra={"trip_id": str(trip_id), "error": str(exc)},
            )
