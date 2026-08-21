"""Shared column mixins.

Primary keys
------------
Business entities use ``uuid`` primary keys, generated in the database via
``gen_random_uuid()`` (pgcrypto, available in core PostgreSQL 13+).  Reasons:

* ids appear in URLs and in MQTT topics, and a sequential integer there leaks
  tenant volume and invites enumeration of other tenants' rows;
* a client can generate an id before insert, which is what makes idempotent
  retries workable;
* multi-region / sharded futures do not need a coordinated sequence.

The cost is index locality: random UUIDs scatter B-tree inserts.  That cost is
real only on the highest-volume table, so ``telemetry_readings`` deliberately
uses a ``BIGINT`` identity key instead — it is an append-only, time-ordered log
that nobody addresses individually by URL.  Different access pattern, different
key.

Timestamps
----------
``TIMESTAMPTZ`` everywhere, defaulted by the database (``now()``), never by the
application.  A default computed in Python is the wall clock of whichever
container happened to serve the request; ``now()`` is one clock for the whole
system, which matters when a trip's ``started_at`` and its first telemetry row
are written from different processes.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import DateTime, func, text
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import Mapped, mapped_column


class UUIDPrimaryKeyMixin:
    id: Mapped[uuid.UUID] = mapped_column(
        PgUUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        index=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        # onupdate is client-side; the migration also installs a trigger-free
        # convention: every UPDATE in the repositories sets updated_at
        # explicitly via this hook.
        onupdate=func.now(),
    )
