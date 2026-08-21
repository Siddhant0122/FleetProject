from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import select, update

from app.domain.alerts.types import AlertDeliveryStatus, AlertSeverity, AlertType
from app.domain.organizations.tenant import TenantScope
from app.models.alert import Alert
from app.repositories.base import Page, SqlAlchemyRepository


class AlertRepository(SqlAlchemyRepository):
    async def get_in_scope(self, alert_id: uuid.UUID, scope: TenantScope) -> Alert | None:
        stmt = select(Alert).where(Alert.id == alert_id)
        stmt = scope.apply(stmt, Alert.organization_id)
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def get_unscoped(self, alert_id: uuid.UUID) -> Alert | None:
        """For the email worker, which acts as the system principal and needs to
        record delivery outcome on an alert it dequeued by id.
        """
        return await self._session.get(Alert, alert_id)

    async def list_in_scope(
        self,
        scope: TenantScope,
        *,
        limit: int,
        offset: int,
        alert_type: AlertType | None = None,
        severity: AlertSeverity | None = None,
        vehicle_id: uuid.UUID | None = None,
        trip_id: uuid.UUID | None = None,
        since: datetime | None = None,
    ) -> Page[Alert]:
        stmt = select(Alert)
        stmt = scope.apply(stmt, Alert.organization_id)
        if alert_type is not None:
            stmt = stmt.where(Alert.alert_type == alert_type.value)
        if severity is not None:
            # Filtered server-side so that `total` and the returned page agree.
            # A client-side severity filter would narrow the rows shown while
            # leaving `total` counting the unfiltered set, so the pager and the
            # list would disagree — which reads as a bug to the user.
            stmt = stmt.where(Alert.severity == severity.value)
        if vehicle_id is not None:
            stmt = stmt.where(Alert.vehicle_id == vehicle_id)
        if trip_id is not None:
            stmt = stmt.where(Alert.trip_id == trip_id)
        if since is not None:
            stmt = stmt.where(Alert.created_at >= since)
        # Matches ix_alerts_organization_id_created_at (org, created_at DESC).
        stmt = stmt.order_by(Alert.created_at.desc())
        rows, total = await self._paginate(stmt, limit, offset)
        return Page(items=rows, total=total, limit=limit, offset=offset)

    def add(self, alert: Alert) -> Alert:
        self._session.add(alert)
        return alert

    async def flush(self) -> None:
        await self._session.flush()

    async def mark_delivery_result(
        self,
        alert_id: uuid.UUID,
        *,
        status: AlertDeliveryStatus,
        delivered_at: datetime | None = None,
        error: str | None = None,
    ) -> None:
        """Record the outcome of an email attempt.

        ``delivery_attempts`` increments on every call, including failures, so
        the retry count is visible in the data rather than only in the worker's
        memory — which is what lets an operator distinguish "never tried" from
        "tried five times and the mailbox is rejecting us".
        """
        await self._session.execute(
            update(Alert)
            .where(Alert.id == alert_id)
            .values(
                delivery_status=status.value,
                delivered_at=delivered_at,
                delivery_error=(error[:1024] if error else None),
                delivery_attempts=Alert.delivery_attempts + 1,
            )
        )
