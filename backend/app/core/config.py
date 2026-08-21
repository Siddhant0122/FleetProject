"""Typed application configuration.

Why a single settings object
---------------------------
Every runtime knob (credentials, thresholds, limits) enters the process through
exactly one place.  That gives us:

* one thing to validate at boot — the process refuses to start on a bad config
  instead of failing at 3am on the first request that touches SMTP;
* no ``os.environ`` reads scattered through business logic, so services stay
  unit-testable by constructing them with an explicit ``Settings``;
* a documented surface (`.env.example`) that doubles as deployment docs.

Settings are read once and cached (`get_settings`).  FastAPI dependencies and
workers both go through that accessor, so tests can override the cache.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from functools import lru_cache
from typing import Literal

from pydantic import Field, PostgresDsn, RedisDsn, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_RATE_SPEC = re.compile(r"^(\d+)\s*/\s*(\d+)$")


@dataclass(frozen=True, slots=True)
class RateLimitPolicy:
    """A parsed ``"<limit>/<window_seconds>"`` rate-limit specification."""

    limit: int
    window_seconds: int

    @classmethod
    def parse(cls, raw: str) -> "RateLimitPolicy":
        match = _RATE_SPEC.match(raw.strip())
        if not match:
            raise ValueError(
                f"invalid rate limit spec {raw!r}; expected '<count>/<seconds>' e.g. '100/60'"
            )
        limit, window = int(match.group(1)), int(match.group(2))
        if limit < 1 or window < 1:
            raise ValueError(f"rate limit spec {raw!r} must use positive integers")
        return cls(limit=limit, window_seconds=window)

    def __str__(self) -> str:  # used in the Retry-After / headers
        return f"{self.limit}/{self.window_seconds}s"


class Environment(str, Enum):
    development = "development"
    staging = "staging"
    production = "production"

    @property
    def is_production(self) -> bool:
        return self is Environment.production


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env", "../.env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ---- Runtime ---------------------------------------------------------
    ENVIRONMENT: Environment = Environment.development
    LOG_LEVEL: str = "INFO"
    LOG_JSON: bool = True
    APP_NAME: str = "fleet-telemetry"
    API_PREFIX: str = "/api/v1"

    # ---- PostgreSQL ------------------------------------------------------
    DATABASE_URL: PostgresDsn = Field(
        default="postgresql+asyncpg://fleet:fleet@localhost:5432/fleet"
    )
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 5
    DB_POOL_TIMEOUT_SECONDS: int = 10
    DB_ECHO: bool = False

    # ---- Redis -----------------------------------------------------------
    REDIS_URL: RedisDsn = Field(default="redis://localhost:6379/0")

    # ---- JWT -------------------------------------------------------------
    JWT_SECRET: str = "insecure-development-secret-change-me"
    JWT_ALGORITHM: Literal["HS256", "HS384", "HS512"] = "HS256"
    JWT_ACCESS_TOKEN_TTL_MINUTES: int = 60

    # ---- MQTT ------------------------------------------------------------
    MQTT_BROKER: str = "broker.emqx.io"
    MQTT_PORT: int = 1883
    MQTT_USERNAME: str | None = None
    MQTT_PASSWORD: str | None = None
    MQTT_TLS_ENABLED: bool = False
    # int, not Literal[0, 1, 2]: values arriving from a .env file or a
    # container env_file are always strings, and pydantic will not coerce a
    # string into an *int* Literal. Declaring it Literal made every
    # env-file-based deployment fail at boot with a confusing literal_error.
    # A plain int plus an explicit range check accepts "1" and still rejects 7.
    MQTT_QOS: int = 1
    MQTT_TOPIC_PREFIX: str = "fleet-demo"
    MQTT_CLIENT_ID_PREFIX: str = "fleet-backend"
    MQTT_INGEST_QUEUE_SIZE: int = 10_000
    MQTT_PROCESSOR_CONCURRENCY: int = 4

    # ---- Email -----------------------------------------------------------
    EMAIL_PROVIDER: Literal["smtp", "console", "mock"] = "console"
    EMAIL_FROM: str = "alerts@fleet.local"
    EMAIL_FROM_NAME: str = "Fleet Telemetry Alerts"
    SMTP_HOST: str | None = None
    SMTP_PORT: int = 587
    SMTP_USERNAME: str | None = None
    SMTP_PASSWORD: str | None = None
    SMTP_USE_TLS: bool = True
    SMTP_USE_SSL: bool = False
    SMTP_TIMEOUT_SECONDS: int = 15

    # ---- Rate limiting ---------------------------------------------------
    RATE_LIMIT_ENABLED: bool = True
    RATE_LIMIT_LOGIN: str = "5/60"
    RATE_LIMIT_API: str = "100/60"
    RATE_LIMIT_WRITE: str = "30/60"
    RATE_LIMIT_EXPORT: str = "10/60"
    RATE_LIMIT_UPLOAD: str = "10/300"
    RATE_LIMIT_WEBSOCKET: str = "20/60"
    RATE_LIMIT_FAIL_MODE: Literal["fail_open", "fail_closed"] = "fail_open"

    # ---- Domain thresholds ----------------------------------------------
    DEVIATION_THRESHOLD_METERS: float = 150.0
    DEVIATION_ALERT_COOLDOWN_SECONDS: int = 900
    DEVIATION_CLEAR_HYSTERESIS_METERS: float = 100.0
    VEHICLE_OFFLINE_THRESHOLD_SECONDS: int = 60
    TELEMETRY_MAX_CLOCK_SKEW_SECONDS: int = 300
    TELEMETRY_MAX_AGE_SECONDS: int = 3600

    # ---- Uploads ---------------------------------------------------------
    ROUTE_UPLOAD_MAX_BYTES: int = 2 * 1024 * 1024
    ROUTE_MAX_POINTS: int = 20_000

    # ---- CORS ------------------------------------------------------------
    CORS_ALLOW_ORIGINS: str = "http://localhost:5173"

    # ---- Seed ------------------------------------------------------------
    SEED_SUPER_ADMIN_EMAIL: str = "admin@fleet.example.com"
    SEED_SUPER_ADMIN_PASSWORD: str = "ChangeMe123!"
    SEED_DEMO_USER_PASSWORD: str = "ChangeMe123!"

    # ------------------------------------------------------------------ #
    # Validation
    # ------------------------------------------------------------------ #
    @field_validator(
        "RATE_LIMIT_LOGIN",
        "RATE_LIMIT_API",
        "RATE_LIMIT_WRITE",
        "RATE_LIMIT_EXPORT",
        "RATE_LIMIT_UPLOAD",
        "RATE_LIMIT_WEBSOCKET",
    )
    @classmethod
    def _validate_rate_specs(cls, value: str) -> str:
        RateLimitPolicy.parse(value)  # raises on malformed spec -> boot fails fast
        return value

    @field_validator("MQTT_TOPIC_PREFIX")
    @classmethod
    def _sanitise_mqtt_topic_prefix(cls, value: str) -> str:
        """Coerce the prefix into something legal for an MQTT topic filter.

        The prefix is interpolated into a subscription filter
        (``<prefix>/telemetry/+``). MQTT reserves ``+`` and ``#`` as wildcards,
        each of which must occupy an entire level, so a prefix containing either
        produces a filter paho rejects with ``Invalid subscription filter``.

        This originally *raised*, on the reasoning that failing fast beats
        booting with a broken ingestion path. That was the wrong call in
        practice, for a reason worth recording: platforms that auto-generate
        secrets (Render ``generateValue``) emit base64, which contains ``+`` and
        ``/`` -- and on a free tier there may be no shell and a locked
        environment editor, so the operator cannot necessarily fix the value.
        Refusing to boot then means a permanently dead deployment, which is
        strictly worse than a running one with a renamed topic namespace.

        So: sanitise deterministically and complain loudly. The effective prefix
        is logged at WARNING when it differs from the input, and the API reports
        each vehicle's real topic via ``telemetry_topic`` -- so a publisher
        discovers the correct topic from the server instead of having to
        reconstruct it and hope the two agree.
        """
        raw = (value or "").strip()
        cleaned = "".join(ch if (ch.isalnum() or ch in "-_.") else "-" for ch in raw)
        cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-.")
        if not cleaned:
            cleaned = "fleet-default"
        if cleaned != raw:
            # print, not logger: this runs during Settings construction, which
            # happens before configure_logging() has installed a handler.
            print(
                f"[config] WARNING: MQTT_TOPIC_PREFIX {raw!r} is not a legal MQTT "
                f"topic level (MQTT reserves '+' and '#' as wildcards and '/' as "
                f"the separator). Using {cleaned!r} instead. Every publisher must "
                f"use this same effective value; the API reports it per vehicle as "
                f"telemetry_topic.",
                flush=True,
            )
        return cleaned

    @field_validator("MQTT_QOS")
    @classmethod
    def _validate_mqtt_qos(cls, value: int) -> int:
        if value not in (0, 1, 2):
            raise ValueError("MQTT_QOS must be 0, 1 or 2")
        return value

    @field_validator("LOG_LEVEL")
    @classmethod
    def _validate_log_level(cls, value: str) -> str:
        allowed = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        upper = value.upper()
        if upper not in allowed:
            raise ValueError(f"LOG_LEVEL must be one of {sorted(allowed)}")
        return upper

    @model_validator(mode="after")
    def _validate_production_safety(self) -> "Settings":
        """Refuse to boot production with development defaults.

        A misconfigured JWT secret is a total authentication bypass for anyone
        who has read this repository, so it is a boot-time error, not a warning.
        """
        if self.ENVIRONMENT.is_production:
            problems: list[str] = []
            if "change" in self.JWT_SECRET.lower() or "insecure" in self.JWT_SECRET.lower():
                problems.append("JWT_SECRET still holds a placeholder value")
            if len(self.JWT_SECRET) < 32:
                problems.append("JWT_SECRET must be at least 32 characters")
            if self.EMAIL_PROVIDER == "smtp" and not self.SMTP_HOST:
                problems.append("EMAIL_PROVIDER=smtp requires SMTP_HOST")
            if "*" in self.CORS_ALLOW_ORIGINS:
                problems.append("CORS_ALLOW_ORIGINS may not be a wildcard in production")
            if problems:
                raise ValueError(
                    "unsafe production configuration: " + "; ".join(problems)
                )
        if self.SMTP_USE_SSL and self.SMTP_USE_TLS:
            raise ValueError("SMTP_USE_SSL and SMTP_USE_TLS are mutually exclusive")
        if self.DEVIATION_CLEAR_HYSTERESIS_METERS >= self.DEVIATION_THRESHOLD_METERS:
            raise ValueError(
                "DEVIATION_CLEAR_HYSTERESIS_METERS must be smaller than "
                "DEVIATION_THRESHOLD_METERS, otherwise deviations can never clear"
            )
        return self

    # ------------------------------------------------------------------ #
    # Derived accessors
    # ------------------------------------------------------------------ #
    @property
    def cors_origins(self) -> list[str]:
        return [o.strip() for o in self.CORS_ALLOW_ORIGINS.split(",") if o.strip()]

    @staticmethod
    def _with_driver(url: str, driver: str) -> str:
        """Force a specific SQLAlchemy driver onto a PostgreSQL URL.

        Managed providers inject a bare libpq URL — Render and Heroku both hand
        you ``postgresql://...`` (Heroku historically ``postgres://``). Passed
        through unchanged, SQLAlchemy picks its default driver (psycopg2), which
        is not installed here, so the app died at boot with
        ``ModuleNotFoundError: No module named 'psycopg2'`` — a confusing error
        for what is really a URL-scheme mismatch.

        Normalising here rather than asking every deployment to rewrite the
        variable means the provider-supplied value works as-is, which is the
        whole point of ``fromDatabase``-style injection.

        Also translates libpq's ``sslmode`` to the ``ssl`` parameter the asyncpg
        dialect understands; asyncpg rejects ``sslmode`` outright, so a URL
        copied from a provider dashboard would otherwise fail to connect.
        """
        scheme, separator, remainder = url.partition("://")
        # postgres:// is a legacy alias SQLAlchemy no longer accepts.
        base = scheme.split("+", 1)[0]
        if base == "postgres":
            base = "postgresql"

        if driver == "asyncpg":
            # libpq spells it "sslmode"; the asyncpg dialect spells it "ssl" and
            # rejects the libpq name outright. A URL copied from a provider
            # dashboard therefore fails to connect until it is translated.
            # A plain replace (not a regex) keeps the value intact.
            remainder = remainder.replace("sslmode=", "ssl=")

        return f"{base}+{driver}{separator}{remainder}"

    @property
    def sqlalchemy_url(self) -> str:
        """The URL the application uses (async driver)."""
        return self._with_driver(str(self.DATABASE_URL), "asyncpg")

    @property
    def alembic_url(self) -> str:
        """Alembic runs synchronously; it needs the sync driver."""
        return self._with_driver(str(self.DATABASE_URL), "psycopg")

    @property
    def redis_url(self) -> str:
        return str(self.REDIS_URL)

    # --- rate limit policies ---------------------------------------------
    @property
    def rate_limit_login(self) -> RateLimitPolicy:
        return RateLimitPolicy.parse(self.RATE_LIMIT_LOGIN)

    @property
    def rate_limit_api(self) -> RateLimitPolicy:
        return RateLimitPolicy.parse(self.RATE_LIMIT_API)

    @property
    def rate_limit_write(self) -> RateLimitPolicy:
        return RateLimitPolicy.parse(self.RATE_LIMIT_WRITE)

    @property
    def rate_limit_export(self) -> RateLimitPolicy:
        return RateLimitPolicy.parse(self.RATE_LIMIT_EXPORT)

    @property
    def rate_limit_upload(self) -> RateLimitPolicy:
        return RateLimitPolicy.parse(self.RATE_LIMIT_UPLOAD)

    @property
    def rate_limit_websocket(self) -> RateLimitPolicy:
        return RateLimitPolicy.parse(self.RATE_LIMIT_WEBSOCKET)

    # --- MQTT topics -------------------------------------------------------
    @property
    def mqtt_telemetry_topic_wildcard(self) -> str:
        """Subscription pattern: ``<prefix>/telemetry/+``.

        The trailing segment is the vehicle UUID.  It is treated as an
        *untrusted hint*: the consumer resolves the vehicle from PostgreSQL and
        derives ``organization_id`` from that row, never from the topic.
        """
        return f"{self.MQTT_TOPIC_PREFIX}/telemetry/+"

    def mqtt_telemetry_topic(self, vehicle_id: str) -> str:
        return f"{self.MQTT_TOPIC_PREFIX}/telemetry/{vehicle_id}"

    def mqtt_command_topic(self, vehicle_id: str) -> str:
        """Backend -> device channel used to gate the simulator on trip state."""
        return f"{self.MQTT_TOPIC_PREFIX}/commands/{vehicle_id}"

    @property
    def mqtt_command_topic_wildcard(self) -> str:
        return f"{self.MQTT_TOPIC_PREFIX}/commands/+"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Process-wide settings singleton (cache cleared in tests)."""
    return Settings()
