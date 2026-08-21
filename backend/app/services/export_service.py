"""CSV export of a trip's telemetry.

Streaming, and why it is not optional
-------------------------------------
A trip at 0.5 Hz for eight hours is ~14 000 readings; a long-haul multi-day trip
is hundreds of thousands.  Building that CSV in memory means the API process
holds the whole file per concurrent export — a handful of simultaneous requests
on a large trip is an OOM kill, which takes down every other request on that
worker too.

So the export is a generator: it pulls batches from the database via keyset
pagination (``TelemetryRepository.stream_for_trip``) and yields encoded rows.
Peak memory is one batch, regardless of trip size, and the client starts
receiving bytes immediately instead of waiting for the whole file.

The consequence to be honest about: HTTP status and headers are already sent
when streaming begins, so a failure mid-stream cannot become a 500 — the client
receives a truncated file.  That is why authorization and existence are resolved
*before* the first byte is yielded, and why a trailing metadata comment is
emitted: its presence is how a client can tell a complete download from a
truncated one.

Tenant authorization
--------------------
The trip is loaded with ``TenantScope`` first, so a guessed trip id from another
organization returns 404 before any query touches telemetry.  The row query is
*also* tenant-scoped (``stream_for_trip`` applies the scope), so there are two
independent barriers on the one endpoint that emits raw customer data in bulk.
"""

from __future__ import annotations

import csv
import io
import uuid
from datetime import datetime, timezone
from typing import AsyncIterator

from app.core.exceptions import TenantAccessError
from app.core.logging import get_logger
from app.domain.organizations.tenant import TenantScope
from app.domain.users.principal import Principal
from app.domain.users.roles import Permission
from app.models.trip import Trip
from app.repositories.telemetry_repository import TelemetryRepository
from app.repositories.trip_repository import TripRepository

logger = get_logger(__name__)

CSV_COLUMNS = [
    "recorded_at",
    "ingested_at",
    "vehicle_device_code",
    "trip_id",
    "latitude",
    "longitude",
    "temperature_c",
    "humidity_pct",
    "dew_point_c",
    "elevation_m",
    "route_distance_meters",
]

#: Rows per database round trip.  1000 keeps the query cheap and the first byte
#: fast; larger batches buy little and raise peak memory proportionally.
BATCH_SIZE = 1000


class ExportService:
    def __init__(
        self, trips: TripRepository, telemetry: TelemetryRepository
    ) -> None:
        self._trips = trips
        self._telemetry = telemetry

    async def resolve_trip(
        self, *, principal: Principal, scope: TenantScope, trip_id: uuid.UUID
    ) -> Trip:
        """Authorize and load the trip *before* streaming starts."""
        principal.require(Permission.EXPORT_DATA)
        trip = await self._trips.get_in_scope_with_relations(trip_id, scope)
        if trip is None:
            # 404 rather than 403: the brief's "never allow a user to export
            # another organization's trip by guessing its ID" also means not
            # confirming that the id exists.
            raise TenantAccessError("Trip not found.")
        return trip

    @staticmethod
    def filename_for(trip: Trip) -> str:
        """A stable, safe download name.

        Built from ids and timestamps only — never from user-supplied text — so
        it cannot carry a header-injection payload into
        ``Content-Disposition``.
        """
        device = trip.vehicle.device_code if trip.vehicle else "vehicle"
        safe_device = "".join(c for c in device if c.isalnum() or c in "-_")[:32]
        stamp = (trip.started_at or trip.created_at).strftime("%Y%m%d-%H%M%S")
        return f"trip-{safe_device}-{stamp}-{str(trip.id)[:8]}.csv"

    async def stream_csv(
        self, *, trip: Trip, scope: TenantScope
    ) -> AsyncIterator[bytes]:
        """Yield the CSV as UTF-8 bytes.

        A ``StringIO`` is reused per chunk with the ``csv`` module doing the
        quoting.  Hand-rolled ``",".join(...)`` would corrupt any field
        containing a comma or a quote — and while our numeric columns are safe
        today, a text column added later would silently break every consumer's
        parser.
        """
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\n")
        device_code = trip.vehicle.device_code if trip.vehicle else ""

        # UTF-8 BOM: Excel on Windows otherwise interprets UTF-8 as the system
        # codepage and mangles non-ASCII. Cheap, and this file gets opened in
        # Excel far more often than in a text editor.
        yield "﻿".encode("utf-8")

        writer.writerow(CSV_COLUMNS)
        yield self._drain(buffer)

        row_count = 0
        async for batch in self._telemetry.stream_for_trip(
            trip.id, scope, batch_size=BATCH_SIZE
        ):
            for reading in batch:
                writer.writerow(
                    [
                        _iso(reading.recorded_at),
                        _iso(reading.ingested_at),
                        device_code,
                        str(reading.trip_id),
                        f"{reading.latitude:.6f}",
                        f"{reading.longitude:.6f}",
                        f"{reading.temperature_c:.2f}",
                        f"{reading.humidity_pct:.2f}",
                        f"{reading.dew_point_c:.2f}",
                        f"{reading.elevation_m:.2f}",
                        (
                            f"{reading.route_distance_meters:.1f}"
                            if reading.route_distance_meters is not None
                            else ""
                        ),
                    ]
                )
                row_count += 1
            yield self._drain(buffer)

        # Completion marker: a client that receives this knows the stream was
        # not cut short.  Without it, a connection dropped at row 40 000 is
        # indistinguishable from a trip that had 40 000 rows.
        writer.writerow([])
        writer.writerow(
            [
                f"# exported {row_count} readings for trip {trip.id} at "
                f"{_iso(datetime.now(timezone.utc))} — end of file"
            ]
        )
        yield self._drain(buffer)

        logger.info(
            "trip exported",
            extra={
                "trip_id": str(trip.id),
                "organization_id": str(trip.organization_id),
                "row_count": row_count,
            },
        )

    @staticmethod
    def _drain(buffer: io.StringIO) -> bytes:
        """Take everything written so far and reset the buffer."""
        data = buffer.getvalue().encode("utf-8")
        buffer.seek(0)
        buffer.truncate(0)
        return data


def _iso(value: datetime | None) -> str:
    """ISO-8601 in UTC.

    Explicitly normalised: a CSV of mixed-offset timestamps is a trap for
    whoever loads it into a spreadsheet, and the naive-datetime case (a driver
    that dropped tzinfo) would otherwise export as a timestamp with no zone at
    all.
    """
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()
