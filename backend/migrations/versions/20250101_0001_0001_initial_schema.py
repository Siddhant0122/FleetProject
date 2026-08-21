"""Initial schema: tenants, identity, fleet, trips, telemetry, routes, alerts.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2025-01-01 00:00:00+00:00

This migration is the authoritative definition of the schema.
``Base.metadata.create_all()`` is never used outside a throwaway test database:
it cannot express a partial unique index, a functional index, or a CHECK
constraint added later, and it gives no way to roll a change back.

The two indexes that carry the system's core invariants — and which
``create_all`` could not produce — are:

* ``uq_trips_one_active_per_vehicle`` — partial unique on
  ``trips(vehicle_id) WHERE status='RUNNING'``.  The guarantee that two
  concurrent "start trip" requests cannot both succeed.
* ``uq_route_deviations_one_open_per_trip`` — partial unique on
  ``route_deviations(trip_id) WHERE resolved_at IS NULL``.  The guarantee that
  concurrent telemetry processors cannot open two deviation episodes for one
  trip, and therefore cannot send two alerts for one excursion.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001_initial_schema"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # gen_random_uuid() lives in pgcrypto on PostgreSQL 12 and is built in from
    # 13 onward.  CREATE EXTENSION IF NOT EXISTS is a no-op on 13+ and makes the
    # migration work on 12 as well, rather than failing on a default-column
    # expression that does not exist yet.
    op.execute("CREATE EXTENSION IF NOT EXISTS pgcrypto")

    # ---------------------------------------------------------------- #
    # organizations — the tenant root
    # ---------------------------------------------------------------- #
    op.create_table(
        "organizations",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("slug", sa.String(length=64), nullable=False),
        sa.Column("contact_email", sa.String(length=320), nullable=True),
        sa.Column(
            "is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(
            "length(trim(name)) > 0", name="ck_organizations_name_not_blank"
        ),
        sa.CheckConstraint(
            "slug ~ '^[a-z0-9][a-z0-9-]{1,62}$'", name="ck_organizations_slug_format"
        ),
    )
    op.create_index("ix_organizations_slug", "organizations", ["slug"], unique=True)

    # ---------------------------------------------------------------- #
    # users
    # ---------------------------------------------------------------- #
    op.create_table(
        "users",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        # Nullable: exactly the SUPER_ADMIN rows have no tenant.  The CHECK
        # below makes that a database invariant rather than a convention.
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("email", sa.String(length=320), nullable=False),
        sa.Column("password_hash", sa.String(length=255), nullable=False),
        sa.Column("full_name", sa.String(length=255), nullable=False),
        sa.Column("role", sa.String(length=32), nullable=False),
        sa.Column(
            "is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False
        ),
        sa.Column("last_login_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "receives_alerts",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"], ondelete="CASCADE"
        ),
        sa.CheckConstraint(
            "(role = 'SUPER_ADMIN' AND organization_id IS NULL) OR "
            "(role <> 'SUPER_ADMIN' AND organization_id IS NOT NULL)",
            name="ck_users_role_org_consistency",
        ),
        sa.CheckConstraint(
            "role IN ('SUPER_ADMIN', 'ORG_ADMIN', 'ORG_USER')",
            name="ck_users_role_valid",
        ),
        sa.CheckConstraint("position('@' in email) > 1", name="ck_users_email_shape"),
    )
    # Case-insensitive uniqueness.  A plain UNIQUE(email) would let Bob@x.com and
    # bob@x.com coexist, which is an account-confusion vector at login.  This
    # index also serves the login lookup, so login is one index probe.
    op.execute(
        "CREATE UNIQUE INDEX uq_users_email_lower ON users (lower(email))"
    )
    op.create_index(
        "ix_users_organization_id_email", "users", ["organization_id", "email"]
    )

    # ---------------------------------------------------------------- #
    # vehicles
    # ---------------------------------------------------------------- #
    op.create_table(
        "vehicles",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("device_code", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("make", sa.String(length=128), nullable=True),
        sa.Column("model", sa.String(length=128), nullable=True),
        sa.Column("license_plate", sa.String(length=32), nullable=True),
        sa.Column(
            "is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False
        ),
        # Presence cache, written in the same transaction as each telemetry
        # insert so it can never disagree with the reading log.
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_latitude", sa.Float(), nullable=True),
        sa.Column("last_longitude", sa.Float(), nullable=True),
        sa.Column("last_speed_kph", sa.Float(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"], ondelete="CASCADE"
        ),
        # Unique *within* a tenant, not globally: two customers may both run a
        # "TRK-014", and a global constraint would leak their existence via 409.
        sa.UniqueConstraint(
            "organization_id", "device_code", name="uq_vehicles_org_device_code"
        ),
        sa.CheckConstraint(
            "last_latitude IS NULL OR (last_latitude BETWEEN -90 AND 90)",
            name="ck_vehicles_last_latitude_range",
        ),
        sa.CheckConstraint(
            "last_longitude IS NULL OR (last_longitude BETWEEN -180 AND 180)",
            name="ck_vehicles_last_longitude_range",
        ),
        sa.CheckConstraint("length(trim(name)) > 0", name="ck_vehicles_name_not_blank"),
    )
    op.create_index(
        "ix_vehicles_organization_id_name", "vehicles", ["organization_id", "name"]
    )
    op.create_index(
        "ix_vehicles_organization_id_last_seen_at",
        "vehicles",
        ["organization_id", "last_seen_at"],
    )

    # ---------------------------------------------------------------- #
    # planned_routes
    # ---------------------------------------------------------------- #
    op.create_table(
        "planned_routes",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("description", sa.String(length=1024), nullable=True),
        sa.Column("source_filename", sa.String(length=512), nullable=True),
        sa.Column(
            "source_format",
            sa.String(length=16),
            server_default=sa.text("'kml'"),
            nullable=False,
        ),
        # JSONB rather than a child points table: a 20 000-vertex route is only
        # ever read all at once, so normalising it buys nothing and costs a join
        # plus 20 000 row headers.  JSONB (not TEXT) so a corrupt geometry
        # cannot be stored.
        sa.Column("geometry", postgresql.JSONB(), nullable=False),
        sa.Column("point_count", sa.Integer(), nullable=False),
        sa.Column("total_length_meters", sa.Float(), nullable=False),
        sa.Column("bbox", postgresql.JSONB(), nullable=False),
        sa.Column("created_by_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"], ondelete="CASCADE"
        ),
        # SET NULL, not CASCADE: losing the uploader's account must not delete
        # fleet configuration.
        sa.ForeignKeyConstraint(
            ["created_by_user_id"], ["users.id"], ondelete="SET NULL"
        ),
        sa.UniqueConstraint(
            "organization_id", "name", name="uq_planned_routes_org_name"
        ),
        sa.CheckConstraint("point_count >= 2", name="ck_planned_routes_min_points"),
        sa.CheckConstraint(
            "total_length_meters > 0", name="ck_planned_routes_positive_length"
        ),
        sa.CheckConstraint(
            "jsonb_typeof(geometry) = 'array'",
            name="ck_planned_routes_geometry_array",
        ),
    )
    op.create_index(
        "ix_planned_routes_organization_id_created_at",
        "planned_routes",
        ["organization_id", "created_at"],
    )

    # ---------------------------------------------------------------- #
    # trips
    # ---------------------------------------------------------------- #
    op.create_table(
        "trips",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        # Denormalised from vehicles so every tenant predicate and every
        # authorization check is single-table.  Requiring a join to establish
        # ownership is how tenant leaks get written.
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("vehicle_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("planned_route_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "status",
            sa.String(length=16),
            server_default=sa.text("'NOT_STARTED'"),
            nullable=False,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("started_by_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("ended_by_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("notes", sa.String(length=1024), nullable=True),
        # Roll-ups maintained on the ingestion path, so reading a trip list
        # never aggregates over telemetry_readings.
        sa.Column(
            "telemetry_count", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "distance_meters", sa.Float(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "deviation_count", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("max_deviation_meters", sa.Float(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["vehicle_id"], ["vehicles.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["planned_route_id"], ["planned_routes.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["started_by_user_id"], ["users.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(["ended_by_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.CheckConstraint(
            "status IN ('NOT_STARTED', 'RUNNING', 'COMPLETED', 'CANCELLED')",
            name="ck_trips_status_valid",
        ),
        # Timestamps must agree with the state machine: a RUNNING trip with an
        # end time, or a COMPLETED trip that never started, is unstorable.
        sa.CheckConstraint(
            "(status = 'NOT_STARTED' AND started_at IS NULL AND ended_at IS NULL) OR "
            "(status = 'RUNNING'     AND started_at IS NOT NULL AND ended_at IS NULL) OR "
            "(status = 'COMPLETED'   AND started_at IS NOT NULL AND ended_at IS NOT NULL) OR "
            "(status = 'CANCELLED'   AND ended_at IS NOT NULL)",
            name="ck_trips_status_timestamps",
        ),
        sa.CheckConstraint(
            "ended_at IS NULL OR started_at IS NULL OR ended_at >= started_at",
            name="ck_trips_end_after_start",
        ),
    )

    # ================================================================ #
    # THE CONCURRENCY GUARANTEE
    #
    # Partial unique index: at most one RUNNING trip per vehicle, enforced by
    # PostgreSQL rather than by an application check.  Two concurrent start
    # requests can both pass a SELECT-then-INSERT check under READ COMMITTED;
    # neither can pass this.  It is partial so a vehicle may still accumulate
    # unlimited COMPLETED trips and several pre-created NOT_STARTED ones — a
    # full UNIQUE(vehicle_id) would allow exactly one trip ever.
    # ================================================================ #
    op.create_index(
        "uq_trips_one_active_per_vehicle",
        "trips",
        ["vehicle_id"],
        unique=True,
        postgresql_where=sa.text("status = 'RUNNING'"),
    )
    # The hottest query in the system — "the RUNNING trip for this vehicle",
    # once per ingested telemetry message.  Partial, so the index holds one
    # entry per currently-moving vehicle and stays cache-resident regardless of
    # how much trip history accumulates.
    op.create_index(
        "ix_trips_vehicle_id_running",
        "trips",
        ["vehicle_id"],
        postgresql_where=sa.text("status = 'RUNNING'"),
    )
    op.create_index(
        "ix_trips_vehicle_id_started_at", "trips", ["vehicle_id", "started_at"]
    )
    op.create_index(
        "ix_trips_organization_id_started_at", "trips", ["organization_id", "started_at"]
    )
    op.create_index(
        "ix_trips_organization_id_status", "trips", ["organization_id", "status"]
    )

    # ---------------------------------------------------------------- #
    # route_deviations
    # ---------------------------------------------------------------- #
    op.create_table(
        "route_deviations",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("trip_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("vehicle_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("planned_route_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("detected_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("threshold_meters", sa.Float(), nullable=False),
        sa.Column("detected_distance_meters", sa.Float(), nullable=False),
        sa.Column("max_distance_meters", sa.Float(), nullable=False),
        sa.Column("detected_latitude", sa.Float(), nullable=False),
        sa.Column("detected_longitude", sa.Float(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["trip_id"], ["trips.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["vehicle_id"], ["vehicles.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["planned_route_id"], ["planned_routes.id"], ondelete="SET NULL"
        ),
        sa.CheckConstraint(
            "max_distance_meters >= threshold_meters",
            name="ck_route_deviations_distance_over_threshold",
        ),
        sa.CheckConstraint(
            "resolved_at IS NULL OR resolved_at >= detected_at",
            name="ck_route_deviations_resolved_after_detected",
        ),
    )
    # One open episode per trip.  Concurrent telemetry processors can both
    # observe "on route, now over threshold"; this makes the second insert fail,
    # which the service treats as "already open" — so one excursion produces one
    # episode and therefore one alert email.
    op.create_index(
        "uq_route_deviations_one_open_per_trip",
        "route_deviations",
        ["trip_id"],
        unique=True,
        postgresql_where=sa.text("resolved_at IS NULL"),
    )
    op.create_index(
        "ix_route_deviations_organization_id_detected_at",
        "route_deviations",
        ["organization_id", "detected_at"],
    )
    op.create_index(
        "ix_route_deviations_trip_id_detected_at",
        "route_deviations",
        ["trip_id", "detected_at"],
    )

    # ---------------------------------------------------------------- #
    # telemetry_readings — the high-volume table
    # ---------------------------------------------------------------- #
    op.create_table(
        "telemetry_readings",
        # BIGINT identity, not UUID: this is an append-only time series that
        # nobody addresses individually by URL, and a monotonic key keeps B-tree
        # inserts at the right edge of the index instead of scattering pages.
        sa.Column(
            "id",
            sa.BigInteger(),
            sa.Identity(always=False),
            nullable=False,
        ),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("vehicle_id", postgresql.UUID(as_uuid=True), nullable=False),
        # NOT NULL: a reading exists only as part of a trip.  This is the
        # schema-level expression of the trip gate — there is no way to store
        # telemetry outside a trip, so "nothing before start, nothing after
        # stop" cannot be violated by a code path that forgets to check.
        sa.Column("trip_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("message_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("latitude", sa.Float(), nullable=False),
        sa.Column("longitude", sa.Float(), nullable=False),
        sa.Column("temperature_c", sa.Float(), nullable=False),
        sa.Column("humidity_pct", sa.Float(), nullable=False),
        sa.Column("dew_point_c", sa.Float(), nullable=False),
        sa.Column("elevation_m", sa.Float(), nullable=False),
        sa.Column("route_distance_meters", sa.Float(), nullable=True),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "ingested_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["vehicle_id"], ["vehicles.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["trip_id"], ["trips.id"], ondelete="CASCADE"),
        # Idempotency under MQTT at-least-once delivery.  The processor inserts
        # with ON CONFLICT DO NOTHING and treats "0 rows" as "already handled",
        # which is what stops a redelivered message from double-counting
        # telemetry_count and inflating distance_meters.
        sa.UniqueConstraint("trip_id", "message_id", name="uq_telemetry_trip_message"),
        sa.CheckConstraint("latitude BETWEEN -90 AND 90", name="ck_telemetry_latitude"),
        sa.CheckConstraint(
            "longitude BETWEEN -180 AND 180", name="ck_telemetry_longitude"
        ),
        sa.CheckConstraint(
            "humidity_pct BETWEEN 0 AND 100", name="ck_telemetry_humidity"
        ),
        sa.CheckConstraint(
            "temperature_c BETWEEN -90 AND 70", name="ck_telemetry_temperature"
        ),
        sa.CheckConstraint(
            "dew_point_c BETWEEN -90 AND 60", name="ck_telemetry_dew_point"
        ),
        sa.CheckConstraint(
            "elevation_m BETWEEN -500 AND 9000", name="ck_telemetry_elevation"
        ),
    )
    # The dominant read: trip playback / charts / CSV export, always "readings of
    # trip X in time order".  Turns that into one ordered index range scan with
    # no sort step.
    op.create_index(
        "ix_telemetry_trip_id_recorded_at",
        "telemetry_readings",
        ["trip_id", "recorded_at"],
    )
    # Tenant-wide time window: dashboards, retention jobs, and the natural
    # partition key if this table is ever range-partitioned by recorded_at.
    op.create_index(
        "ix_telemetry_organization_id_recorded_at",
        "telemetry_readings",
        ["organization_id", "recorded_at"],
    )
    # "Latest reading per vehicle" (DISTINCT ON) for the live-map hydration.
    op.create_index(
        "ix_telemetry_vehicle_id_recorded_at",
        "telemetry_readings",
        ["vehicle_id", "recorded_at"],
    )

    # ---------------------------------------------------------------- #
    # alerts
    # ---------------------------------------------------------------- #
    op.create_table(
        "alerts",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("organization_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("alert_type", sa.String(length=32), nullable=False),
        sa.Column("severity", sa.String(length=16), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("message", sa.String(length=2048), nullable=False),
        sa.Column("vehicle_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("trip_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("route_deviation_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "context",
            postgresql.JSONB(),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        # Delivery state on the alert row means an operator can answer "did the
        # customer actually get told?" from the dashboard instead of from
        # mail-server logs.  SUPPRESSED is a first-class outcome: the alert
        # happened and is visible in-app, the email was withheld by the cooldown.
        sa.Column(
            "delivery_status",
            sa.String(length=24),
            server_default=sa.text("'PENDING'"),
            nullable=False,
        ),
        sa.Column(
            "delivery_attempts",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("delivery_error", sa.String(length=1024), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["vehicle_id"], ["vehicles.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["trip_id"], ["trips.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["route_deviation_id"], ["route_deviations.id"], ondelete="CASCADE"
        ),
        sa.CheckConstraint(
            "alert_type IN ('ROUTE_DEVIATION', 'ROUTE_RETURN', 'VEHICLE_OFFLINE')",
            name="ck_alerts_type_valid",
        ),
        sa.CheckConstraint(
            "severity IN ('INFO', 'WARNING', 'CRITICAL')",
            name="ck_alerts_severity_valid",
        ),
        sa.CheckConstraint(
            "delivery_status IN ('PENDING', 'NOT_APPLICABLE', 'SENT', 'FAILED', 'SUPPRESSED')",
            name="ck_alerts_delivery_status_valid",
        ),
    )
    # DESC matches the feed's ORDER BY exactly, so the index is walked forwards.
    op.execute(
        "CREATE INDEX ix_alerts_organization_id_created_at "
        "ON alerts (organization_id, created_at DESC)"
    )
    op.create_index("ix_alerts_trip_id", "alerts", ["trip_id"])
    op.create_index(
        "ix_alerts_vehicle_id_created_at", "alerts", ["vehicle_id", "created_at"]
    )


def downgrade() -> None:
    # Reverse dependency order.  Indexes go with their tables, so they are not
    # dropped individually.
    op.drop_table("alerts")
    op.drop_table("telemetry_readings")
    op.drop_table("route_deviations")
    op.drop_table("trips")
    op.drop_table("planned_routes")
    op.drop_table("vehicles")
    op.drop_table("users")
    op.drop_table("organizations")
    # pgcrypto is deliberately left installed: another schema in the same
    # database may depend on it, and dropping a shared extension on a rollback
    # would be a surprising side effect well outside this migration's scope.
