"""Configuration validation.

Every one of these is a boot-time guard. The reason they are worth testing is
that they all protect against a *silent* misconfiguration — a system that starts
happily and is insecure or subtly broken.
"""

from __future__ import annotations

import pytest

from app.core.config import Environment, Settings


def make_settings(**overrides) -> Settings:  # noqa: ANN003
    defaults = {"JWT_SECRET": "a" * 48}
    return Settings(**{**defaults, **overrides})


class TestProductionSafety:
    def test_placeholder_jwt_secret_blocks_production_boot(self) -> None:
        """The single worst misconfiguration: a JWT secret anyone who has read
        this repository knows is a complete authentication bypass. It is a
        boot-time error, not a warning.
        """
        with pytest.raises(ValueError, match="JWT_SECRET"):
            Settings(
                ENVIRONMENT="production",
                JWT_SECRET="CHANGE_ME_generate_a_64_byte_random_secret",
            )

    def test_short_jwt_secret_blocks_production_boot(self) -> None:
        with pytest.raises(ValueError, match="at least 32"):
            Settings(ENVIRONMENT="production", JWT_SECRET="tooshort")

    def test_wildcard_cors_blocks_production_boot(self) -> None:
        """A wildcard origin on an API that returns customer location data."""
        with pytest.raises(ValueError, match="wildcard"):
            Settings(
                ENVIRONMENT="production",
                JWT_SECRET="a" * 48,
                CORS_ALLOW_ORIGINS="*",
            )

    def test_smtp_provider_without_a_host_blocks_production_boot(self) -> None:
        """Otherwise the failure appears at 3am, on the first deviation alert,
        as a worker exception rather than a startup error.
        """
        with pytest.raises(ValueError, match="SMTP_HOST"):
            Settings(
                ENVIRONMENT="production",
                JWT_SECRET="a" * 48,
                EMAIL_PROVIDER="smtp",
                SMTP_HOST=None,
                CORS_ALLOW_ORIGINS="https://fleet.example.com",
            )

    def test_a_valid_production_config_boots(self) -> None:
        settings = Settings(
            ENVIRONMENT="production",
            JWT_SECRET="a" * 48,
            EMAIL_PROVIDER="smtp",
            SMTP_HOST="smtp.example.com",
            CORS_ALLOW_ORIGINS="https://fleet.example.com",
        )
        assert settings.ENVIRONMENT is Environment.production
        assert settings.ENVIRONMENT.is_production is True

    def test_development_tolerates_the_defaults(self) -> None:
        """Local development must not require ceremony, so the guards are
        production-only.
        """
        settings = Settings(ENVIRONMENT="development")
        assert settings.ENVIRONMENT.is_production is False


class TestMutuallyExclusiveOptions:
    def test_smtp_ssl_and_tls_together_are_rejected(self) -> None:
        """Implicit TLS (465) and STARTTLS (587) are different protocols;
        enabling both means one is silently ignored.
        """
        with pytest.raises(ValueError, match="mutually exclusive"):
            make_settings(SMTP_USE_SSL=True, SMTP_USE_TLS=True)


class TestDeviationThresholds:
    def test_hysteresis_must_be_smaller_than_the_threshold(self) -> None:
        """Otherwise the clear condition is negative and a deviation can never
        resolve — the vehicle would stay DEVIATED forever and the partial unique
        index would block any future episode for that trip.
        """
        with pytest.raises(ValueError, match="never clear"):
            make_settings(
                DEVIATION_THRESHOLD_METERS=100.0,
                DEVIATION_CLEAR_HYSTERESIS_METERS=100.0,
            )

    def test_a_sensible_pair_is_accepted(self) -> None:
        settings = make_settings(
            DEVIATION_THRESHOLD_METERS=150.0,
            DEVIATION_CLEAR_HYSTERESIS_METERS=100.0,
        )
        assert settings.DEVIATION_THRESHOLD_METERS == 150.0


class TestLogLevel:
    @pytest.mark.parametrize("level", ["debug", "INFO", "Warning", "ERROR"])
    def test_case_insensitive_and_normalised(self, level: str) -> None:
        assert make_settings(LOG_LEVEL=level).LOG_LEVEL == level.upper()

    def test_an_unknown_level_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="LOG_LEVEL"):
            make_settings(LOG_LEVEL="CHATTY")


class TestDerivedValues:
    def test_cors_origins_are_split_and_trimmed(self) -> None:
        settings = make_settings(
            CORS_ALLOW_ORIGINS="http://a.test , http://b.test,, http://c.test"
        )
        assert settings.cors_origins == [
            "http://a.test",
            "http://b.test",
            "http://c.test",
        ]

    def test_alembic_url_swaps_the_async_driver_for_a_sync_one(self) -> None:
        """Alembic executes DDL synchronously; asyncpg cannot be used there."""
        settings = make_settings(
            DATABASE_URL="postgresql+asyncpg://u:p@host:5432/db"
        )
        assert "+asyncpg" in settings.sqlalchemy_url
        assert "+psycopg" in settings.alembic_url
        assert "+asyncpg" not in settings.alembic_url


class TestMqttTopics:
    def test_topic_prefix_namespaces_the_wildcard(self) -> None:
        """broker.emqx.io is a shared public broker. Without a per-deployment
        prefix, two people running this project would read each other telemetry.
        """
        settings = make_settings(MQTT_TOPIC_PREFIX="fleet-abc123")
        assert settings.mqtt_telemetry_topic_wildcard == "fleet-abc123/telemetry/+"

    def test_per_vehicle_topic_matches_the_wildcard_shape(self) -> None:
        settings = make_settings(MQTT_TOPIC_PREFIX="fleet-abc123")
        topic = settings.mqtt_telemetry_topic("11111111-1111-4111-8111-111111111111")
        assert topic.startswith("fleet-abc123/telemetry/")
        # One segment after the prefix, so it matches the single-level "+" wildcard.
        assert topic.count("/") == settings.mqtt_telemetry_topic_wildcard.count("/")

    def test_command_topic_is_a_separate_namespace(self) -> None:
        """Commands must not land on the telemetry wildcard, or the consumer
        would try to parse its own outbound messages as sensor readings.
        """
        settings = make_settings(MQTT_TOPIC_PREFIX="fleet-abc123")
        command = settings.mqtt_command_topic("vehicle-1")
        assert not command.startswith("fleet-abc123/telemetry/")


class TestEnvFileCoercion:
    """Values from a .env file or a container env_file are always strings.

    Regression guard: `MQTT_QOS` was declared `Literal[0, 1, 2]`, and pydantic
    will not coerce a string into an *int* Literal — so every deployment that
    supplied it through an env file (which is all of them, Docker included)
    failed at boot with an opaque `literal_error`. The bug was invisible in tests
    because the fixtures constructed `Settings(...)` with real ints.

    These tests pass strings the way an env file does.
    """

    @pytest.mark.parametrize("raw", ["0", "1", "2"])
    def test_mqtt_qos_accepts_a_string(self, raw: str) -> None:
        assert make_settings(MQTT_QOS=raw).MQTT_QOS == int(raw)

    @pytest.mark.parametrize("raw", ["3", "-1", "99"])
    def test_mqtt_qos_still_rejects_out_of_range(self, raw: str) -> None:
        with pytest.raises(ValueError, match="MQTT_QOS"):
            make_settings(MQTT_QOS=raw)

    def test_numeric_settings_accept_strings(self) -> None:
        """Every numeric knob has to survive arriving as a string."""
        settings = make_settings(
            MQTT_PORT="8883",
            MQTT_INGEST_QUEUE_SIZE="5000",
            MQTT_PROCESSOR_CONCURRENCY="8",
            DB_POOL_SIZE="20",
            JWT_ACCESS_TOKEN_TTL_MINUTES="30",
            DEVIATION_THRESHOLD_METERS="200.5",
            DEVIATION_CLEAR_HYSTERESIS_METERS="120",
            VEHICLE_OFFLINE_THRESHOLD_SECONDS="90",
            ROUTE_MAX_POINTS="30000",
        )
        assert settings.MQTT_PORT == 8883
        assert settings.MQTT_INGEST_QUEUE_SIZE == 5000
        assert settings.MQTT_PROCESSOR_CONCURRENCY == 8
        assert settings.DB_POOL_SIZE == 20
        assert settings.JWT_ACCESS_TOKEN_TTL_MINUTES == 30
        assert settings.DEVIATION_THRESHOLD_METERS == 200.5
        assert settings.ROUTE_MAX_POINTS == 30000

    @pytest.mark.parametrize("raw", ["true", "false", "True", "0", "1"])
    def test_boolean_settings_accept_env_style_strings(self, raw: str) -> None:
        assert isinstance(make_settings(LOG_JSON=raw).LOG_JSON, bool)

    @pytest.mark.parametrize(
        "provider", ["smtp", "console", "mock"]
    )
    def test_string_literals_are_unaffected(self, provider: str) -> None:
        """String Literals coerce fine — only int Literals were the problem."""
        settings = make_settings(EMAIL_PROVIDER=provider, SMTP_HOST="smtp.test")
        assert settings.EMAIL_PROVIDER == provider


class TestManagedProviderDatabaseUrls:
    """Managed platforms inject a bare libpq URL, not a SQLAlchemy one.

    Render and Heroku hand you ``postgresql://`` (Heroku historically
    ``postgres://``). Passed through unchanged, SQLAlchemy selects its default
    driver — psycopg2, which this project does not install — and the app dies at
    boot with ``ModuleNotFoundError``, which reads like a missing dependency
    rather than a URL-scheme mismatch.

    Normalising means a provider-injected value works as-is, which is the entire
    point of ``fromDatabase``-style secret injection.
    """

    @pytest.mark.parametrize(
        "injected",
        [
            "postgresql://u:p@dpg-abc.oregon-postgres.render.com/fleet",  # Render
            "postgres://u:p@ec2-1-2-3-4.compute.amazonaws.com:5432/d",     # Heroku
            "postgresql+asyncpg://u:p@host:5432/db",                       # already correct
        ],
    )
    def test_app_url_always_uses_asyncpg(self, injected: str) -> None:
        settings = make_settings(DATABASE_URL=injected)
        assert settings.sqlalchemy_url.startswith("postgresql+asyncpg://")

    @pytest.mark.parametrize(
        "injected",
        [
            "postgresql://u:p@dpg-abc.oregon-postgres.render.com/fleet",
            "postgres://u:p@ec2-1-2-3-4.compute.amazonaws.com:5432/d",
            "postgresql+asyncpg://u:p@host:5432/db",
        ],
    )
    def test_alembic_url_always_uses_a_sync_driver(self, injected: str) -> None:
        """Alembic executes DDL synchronously; asyncpg cannot be used there."""
        settings = make_settings(DATABASE_URL=injected)
        assert settings.alembic_url.startswith("postgresql+psycopg://")
        assert "asyncpg" not in settings.alembic_url

    def test_the_app_url_is_actually_loadable_by_sqlalchemy(self) -> None:
        """The regression that matters: the engine must construct.

        Asserting on the string alone would have passed before the fix too.
        """
        from sqlalchemy.ext.asyncio import create_async_engine

        settings = make_settings(
            DATABASE_URL="postgresql://u:p@dpg-abc.oregon-postgres.render.com/fleet"
        )
        engine = create_async_engine(settings.sqlalchemy_url)
        assert engine.dialect.driver == "asyncpg"

    def test_sslmode_is_translated_for_asyncpg(self) -> None:
        """asyncpg rejects libpq's ``sslmode``; the dialect wants ``ssl``.

        A URL copied from a provider dashboard commonly carries
        ``?sslmode=require``, so without translation it fails to connect.
        """
        settings = make_settings(
            DATABASE_URL="postgresql://u:p@host:5432/db?sslmode=require"
        )
        assert "ssl=require" in settings.sqlalchemy_url
        assert "sslmode" not in settings.sqlalchemy_url

    def test_sslmode_is_left_alone_for_the_sync_driver(self) -> None:
        """psycopg speaks libpq, so ``sslmode`` is correct there."""
        settings = make_settings(
            DATABASE_URL="postgresql://u:p@host:5432/db?sslmode=require"
        )
        assert "sslmode=require" in settings.alembic_url


class TestMqttTopicPrefixSanitisation:
    """The prefix must produce a legal MQTT topic filter.

    History worth keeping: Render's ``generateValue`` emitted base64 containing
    ``+``, the MQTT single-level wildcard, so paho rejected the subscription
    inside the on_connect callback -- broker connected, API healthy, ingestion
    silently dead.

    The first fix *raised* at boot. That turned out to be wrong on a platform
    where the operator may have no shell and a locked environment editor: an
    un-bootable deployment is worse than one with a renamed topic namespace. So
    it now sanitises deterministically and complains loudly, and the API reports
    each vehicle's real topic via ``telemetry_topic`` so publishers discover it
    rather than reconstructing it.
    """

    @pytest.mark.parametrize(
        "prefix",
        ["fleet-prod-7f3a9c", "fleet_demo", "fleet.demo.1", "ABC123", "a"],
    )
    def test_legal_prefixes_pass_through_untouched(self, prefix: str) -> None:
        assert make_settings(MQTT_TOPIC_PREFIX=prefix).MQTT_TOPIC_PREFIX == prefix

    @pytest.mark.parametrize(
        ("prefix", "expected"),
        [
            ("aB3+xY9z", "aB3-xY9z"),          # single-level wildcard
            ("aB3#xY9z", "aB3-xY9z"),          # multi-level wildcard
            ("aB3/xY9z", "aB3-xY9z"),          # level separator
            ("has space", "has-space"),
            ("a++b", "a-b"),                    # runs collapse
            ("+lead+", "lead"),                 # edges trimmed
        ],
    )
    def test_illegal_characters_are_replaced(self, prefix: str, expected: str) -> None:
        assert make_settings(MQTT_TOPIC_PREFIX=prefix).MQTT_TOPIC_PREFIX == expected

    @pytest.mark.parametrize("prefix", ["", "   ", "+++", "///", "###"])
    def test_unusable_prefixes_fall_back_to_a_default(self, prefix: str) -> None:
        """Never empty: an empty prefix would produce '/telemetry/+', which is
        legal but silently shares a namespace with every other such deployment.
        """
        assert make_settings(MQTT_TOPIC_PREFIX=prefix).MQTT_TOPIC_PREFIX == "fleet-default"

    @pytest.mark.parametrize(
        "prefix",
        [
            "fleet-prod-7f3a9c",
            "VxKKY+KoRoXwOW+B10P+YXQ8f8yFJLPElDtwuW28DJ8=",  # the real failure
            "a/b#c",
            "",
            "+++",
        ],
    )
    def test_the_resulting_filter_is_always_one_paho_accepts(self, prefix: str) -> None:
        """The assertion that actually matters.

        Checking characters alone would not prove the filter is valid; this hands
        the built topic to paho, which is what rejected it in production.
        """
        import paho.mqtt.client as mqtt

        settings = make_settings(MQTT_TOPIC_PREFIX=prefix)
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        client.subscribe(settings.mqtt_telemetry_topic_wildcard, qos=1)

    def test_sanitisation_is_deterministic(self) -> None:
        """Two processes given the same bad value must agree, or the backend and
        the publisher end up on different topics.
        """
        bad = "VxKKY+KoRoXwOW/B10P#YXQ8"
        first = make_settings(MQTT_TOPIC_PREFIX=bad).MQTT_TOPIC_PREFIX
        second = make_settings(MQTT_TOPIC_PREFIX=bad).MQTT_TOPIC_PREFIX
        assert first == second

    def test_publish_and_subscribe_topics_share_the_prefix(self) -> None:
        """The subscribe wildcard must actually match the publish topic."""
        import paho.mqtt.client as mqtt

        settings = make_settings(MQTT_TOPIC_PREFIX="aB3+xY9z")
        published = settings.mqtt_telemetry_topic(
            "11111111-1111-4111-8111-111111111111"
        )
        assert mqtt.topic_matches_sub(
            settings.mqtt_telemetry_topic_wildcard, published
        )
