"""Configuration precedence, escaping, and validation at explicit boundaries."""

from pathlib import Path
import re

import pytest
from pydantic import ValidationError

from app.util.config import (
    LogFormat,
    LogLevel,
    RecordLimits,
    ApiSettings,
    AppEnvironment,
    ConfigurationError,
    AhlFeedSettings,
    DatabaseSettings,
    IngestionSettings,
    LoggingSettings,
    MlPathSettings,
    TelemetrySettings,
)
from app.util.environment import (
    load_api_settings,
    load_database_settings,
    load_logging_settings,
)


class TestDatabaseSettings:
    @pytest.fixture
    def url_settings(self):
        return load_database_settings(
            {
                "DATABASE_URL": "postgresql://example.test/tradevalue",
                "ENV": "nonprod",
                "DB_USER": "ignored",
                "DB_NAME": "ignored",
                "DB_CONNECT_TIMEOUT": "7",
            }
        )

    def test_database_url_takes_precedence(self, url_settings):
        assert (
            url_settings.database_url.get_secret_value()
            == "postgresql://example.test/tradevalue"
        )
        assert url_settings.environment == AppEnvironment.NONPROD
        assert url_settings.connect_timeout_seconds == 7
        assert url_settings.pool_size == 2
        assert url_settings.max_overflow == 3
        assert url_settings.pool_recycle_seconds == 300

    @pytest.fixture
    def component_settings(self):
        return load_database_settings(
            {
                "ENV": "dev",
                "DB_USER": "trade value",
                "DB_PASSWORD": "secret/@word",
                "DB_HOST": "localhost",
                "DB_PORT": "5433",
                "DB_NAME": "hockey data",
            }
        )

    def test_component_settings_are_url_encoded(self, component_settings):
        assert component_settings.database_url.get_secret_value() == (
            "postgresql://trade%20value:secret%2F%40word@localhost:5433/hockey%20data"
        )

    @pytest.fixture
    def scoped_settings(self):
        return load_database_settings(
            {
                "ENV": "prod",
                "PROD_DATABASE_URL": "postgresql://prod.test/tradevalue",
                "NONPROD_DATABASE_URL": "postgresql://nonprod.test/tradevalue",
                "DATABASE_URL": "postgresql://fallback.test/tradevalue",
            }
        )

    def test_scoped_url_matches_selected_environment(self, scoped_settings):
        assert (
            scoped_settings.database_url.get_secret_value()
            == "postgresql://prod.test/tradevalue"
        )

    @pytest.fixture(
        params=[
            pytest.param(({"ENV": "prod"}, "DATABASE_URL"), id="missing-database-url"),
            pytest.param(
                (
                    {"DATABASE_URL": "postgresql://example.test/db"},
                    "ENV",
                ),
                id="missing-environment",
            ),
            pytest.param(
                (
                    {
                        "ENV": "prod",
                        "DATABASE_URL": "postgresql://example.test/db",
                        "DB_POOL_SIZE": "0",
                    },
                    "DB_POOL_SIZE",
                ),
                id="empty-pool",
            ),
        ]
    )
    def invalid_settings(self, request):
        return request.param

    def test_invalid_database_settings_are_rejected(self, invalid_settings):
        environment, message = invalid_settings
        with pytest.raises(ConfigurationError, match=message):
            load_database_settings(environment)


class TestApiSettings:
    pattern = r"^https://trade-[a-z0-9-]+\.azurestaticapps\.net$"

    @pytest.fixture
    def cors_settings(self):
        return load_api_settings(
            {"CORS_ORIGINS": "https://trade.example, https://preview.example"}
        )

    def test_api_cors_origins_are_trimmed(self, cors_settings):
        assert cors_settings.cors_origins == (
            "https://trade.example",
            "https://preview.example",
        )
        assert cors_settings.cors_origin_regex is None

    @pytest.fixture
    def preview_settings(self):
        return load_api_settings(
            {"CORS_ORIGINS": "https://trade.example", "CORS_ORIGIN_REGEX": self.pattern}
        )

    def test_api_cors_preview_regex_is_optional(self, preview_settings):
        assert preview_settings.cors_origin_regex == self.pattern


class TestSettingsModels:
    @pytest.fixture
    def mapping(self):
        return {
            "ENV": "dev",
            "DATABASE_URL": "postgresql://user:hidden-word@example.test/tradevalue",
        }

    def test_database_url_is_secret(self, mapping):
        settings = DatabaseSettings(**mapping)
        assert "hidden-word" not in repr(settings)
        assert "hidden-word" not in str(settings.model_dump())

    def test_settings_are_frozen(self, mapping):
        with pytest.raises(ValidationError):
            DatabaseSettings(**mapping).pool_size = 5

    @pytest.fixture(
        params=[
            pytest.param(("DB_POOL_SIZE", "0"), id="pool-below-minimum"),
            pytest.param(("ENV", "staging"), id="unknown-environment"),
        ]
    )
    def invalid_entry(self, request):
        return request.param

    def test_validation_error_names_field(self, mapping, invalid_entry):
        name, value = invalid_entry
        with pytest.raises(ValidationError) as failure:
            DatabaseSettings(**(mapping | {name: value}))
        assert failure.value.errors()[0]["loc"] == (name,)

    def test_bad_component_port_is_rejected(self):
        with pytest.raises(ConfigurationError) as failure:
            load_database_settings(
                {"ENV": "dev", "DB_USER": "u", "DB_NAME": "d", "DB_PORT": "70000"}
            )
        assert failure.value.field == "DB_PORT"

    def test_empty_string_means_unset(self, mapping):
        settings = DatabaseSettings(**(mapping | {"DB_POOL_SIZE": ""}))
        assert settings.pool_size == 2

    def test_process_environment_is_ignored(self, mapping, monkeypatch):
        monkeypatch.setenv("DB_POOL_SIZE", "9")
        monkeypatch.setenv("CORS_ORIGINS", "https://stray.example")
        assert DatabaseSettings(**mapping).pool_size == 2
        assert ApiSettings().cors_origins == (
            "http://localhost:5173",
            "http://127.0.0.1:5173",
        )


class TestDiagnosticSettings:
    sha = "0123456789abcdef0123456789abcdef01234567"

    def test_logging_defaults(self):
        settings = LoggingSettings()
        assert (settings.level, settings.format) == (LogLevel.INFO, LogFormat.JSON)
        assert settings.environment is None
        assert settings.release is None

    def test_logging_values_are_parsed(self):
        settings = LoggingSettings(
            LOG_LEVEL="debug",
            LOG_FORMAT="TEXT",
            ENV="Prod",
            GIT_COMMIT_SHA=self.sha,
        )
        assert settings.level is LogLevel.DEBUG
        assert settings.format is LogFormat.TEXT
        assert settings.environment is AppEnvironment.PROD
        assert settings.release == self.sha

    @pytest.fixture(
        params=["LOG_LEVEL", "LOG_FORMAT", "ENV", "GIT_COMMIT_SHA"],
    )
    def bad_name(self, request):
        return request.param

    def test_bad_logging_value_names_field(self, bad_name):
        with pytest.raises(ValidationError) as failure:
            LoggingSettings.model_validate({bad_name: "not-valid"})
        assert failure.value.errors()[0]["loc"] == (bad_name,)

    def test_empty_logging_values_take_defaults(self):
        settings = LoggingSettings(
            LOG_LEVEL="", LOG_FORMAT="", ENV="", GIT_COMMIT_SHA=""
        )
        assert settings == LoggingSettings()

    def test_empty_values_take_defaults_for_other_models(self):
        assert TelemetrySettings(APPLICATIONINSIGHTS_CONNECTION_STRING="") == (
            TelemetrySettings()
        )
        assert (
            IngestionSettings(TRADEVALUE_DATA_DIR="", TRADEVALUE_DATA_BLOB_URL="")
            == IngestionSettings()
        )
        assert AhlFeedSettings(AHL_FEED_KEY="", AHL_SEASON_ID="") == AhlFeedSettings()
        assert (
            MlPathSettings(TRADEVALUE_MODEL_DIR="", TRADEVALUE_EVALUATION_DIR="")
            == MlPathSettings()
        )

    def test_secret_values_are_hidden(self):
        telemetry = TelemetrySettings(
            APPLICATIONINSIGHTS_CONNECTION_STRING="InstrumentationKey=secret-ikey"
        )
        ingestion = IngestionSettings(
            TRADEVALUE_DATA_BLOB_URL="https://acct.example/container?sig=secret-sig"
        )
        feed = AhlFeedSettings(AHL_FEED_KEY="secret-feed")
        database = DatabaseSettings(
            ENV="dev", DATABASE_URL="postgresql://user:secret-word@example.test/db"
        )
        for settings in (telemetry, ingestion, feed, database):
            shown = (
                repr(settings)
                + str(settings)
                + str(settings.model_dump())
                + settings.model_dump_json()
            )
            assert "secret-" not in shown
        assert telemetry.enabled

    @pytest.fixture(
        params=[
            pytest.param(
                (TelemetrySettings, "APPLICATIONINSIGHTS_CONNECTION_STRING"),
                id="telemetry",
            ),
            pytest.param((IngestionSettings, "TRADEVALUE_DATA_BLOB_URL"), id="blob"),
            pytest.param((DatabaseSettings, "DATABASE_URL"), id="database"),
        ]
    )
    def malformed(self, request):
        model, name = request.param
        values = {name: "secret-leak"}
        if model is DatabaseSettings:
            values["ENV"] = "dev"
            values[name] = "secret-leak:::[bad"
        return model, name, values

    def test_validation_error_hides_secret_input(self, malformed):
        model, name, values = malformed
        with pytest.raises(ValidationError) as failure:
            model(**values)
        assert failure.value.errors()[0]["loc"] == (name,)
        assert "secret-leak" not in str(failure.value)

    def test_blob_url_must_be_https_with_path(self):
        for bad in ("http://a.example/c", "https://a.example", "https:///c"):
            with pytest.raises(ValidationError):
                IngestionSettings(TRADEVALUE_DATA_BLOB_URL=bad)

    def test_paths_default_to_none(self):
        assert IngestionSettings().data_dir is None
        assert IngestionSettings().blob_url is None
        assert MlPathSettings().model_dir is None
        assert MlPathSettings().evaluation_dir is None

    def test_paths_are_plain_and_need_not_exist(self):
        assert IngestionSettings(TRADEVALUE_DATA_DIR="nope/data").data_dir == Path(
            "nope/data"
        )
        ml = MlPathSettings(TRADEVALUE_MODEL_DIR="m", TRADEVALUE_EVALUATION_DIR="e")
        assert (ml.model_dir, ml.evaluation_dir) == (Path("m"), Path("e"))

    def test_stray_environment_never_changes_models(self, monkeypatch):
        for name, value in {
            "LOG_LEVEL": "debug",
            "TRADEVALUE_DATA_DIR": "/stray",
            "TRADEVALUE_MODEL_DIR": "/stray",
            "TRADEVALUE_EVALUATION_DIR": "/stray",
            "AHL_SEASON_ID": "9",
            "CORS_ORIGINS": "https://stray.example",
        }.items():
            monkeypatch.setenv(name, value)
        assert LoggingSettings.model_validate({}).level is LogLevel.INFO
        assert IngestionSettings.model_validate({}).data_dir is None
        assert MlPathSettings.model_validate({}).model_dir is None
        assert MlPathSettings.model_validate({}).evaluation_dir is None
        assert AhlFeedSettings.model_validate({}).season_id is None
        assert ApiSettings.model_validate({}).cors_origins == (
            "http://localhost:5173",
            "http://127.0.0.1:5173",
        )


class TestLoggingEnabledAndLimits:
    @pytest.mark.parametrize(
        ("environment", "enabled"),
        [(None, True), ("dev", True), ("nonprod", False), ("prod", False)],
    )
    def test_enabled_follows_environment(self, environment, enabled):
        values = {} if environment is None else {"ENV": environment}
        assert LoggingSettings.model_validate(values).enabled is enabled

    def test_limits_use_defaults(self):
        settings = LoggingSettings.model_validate({"RECORD_BYTES": "1"})
        assert settings.limits == RecordLimits()


DATABASE_BASE = {"ENV": "dev", "DATABASE_URL": "postgresql://example.test/db"}


class TestSingleFieldErrorMessage:
    """One failing field keeps today's "<FIELD> <reason>" message exactly."""

    @pytest.fixture(
        params=[
            pytest.param(
                (
                    load_logging_settings,
                    {"LOG_LEVEL": "loud"},
                    "LOG_LEVEL must be one of DEBUG, INFO, WARNING, ERROR, CRITICAL",
                ),
                id="logging-custom-reason",
            ),
            pytest.param(
                (
                    load_database_settings,
                    DATABASE_BASE | {"DB_POOL_SIZE": "0"},
                    "DB_POOL_SIZE Input should be greater than or equal to 1",
                ),
                id="database-pydantic-reason",
            ),
            pytest.param(
                (
                    load_database_settings,
                    {"ENV": "dev", "DB_USER": "u", "DB_NAME": "d", "DB_PORT": "70000"},
                    "DB_PORT must be between 1 and 65535",
                ),
                id="database-configuration-failure",
            ),
        ]
    )
    def single_failure(self, request):
        return request.param

    def test_message_is_field_then_reason_only(self, single_failure):
        load, values, expected = single_failure
        with pytest.raises(ConfigurationError) as failure:
            load(values)
        assert str(failure.value) == expected

    # Rejects: a multi-field formatter that adds a prefix, a count, or a trailing
    # separator to the one-field message, changing what callers print today.


class TestMultiFieldErrorMessage:
    """Several failing fields are all named, each with its own reason."""

    @pytest.fixture
    def two_bad_logging_values(self):
        return {"LOG_LEVEL": "loud", "LOG_FORMAT": "xml"}

    @pytest.fixture
    def two_bad_database_values(self):
        return DATABASE_BASE | {"DB_POOL_SIZE": "0", "DB_MAX_OVERFLOW": "-1"}

    def test_first_failing_logging_field_stays_on_the_error(
        self, two_bad_logging_values
    ):
        with pytest.raises(ConfigurationError) as failure:
            load_logging_settings(two_bad_logging_values)
        assert failure.value.field == "LOG_LEVEL"

    def test_first_failing_database_field_stays_on_the_error(
        self, two_bad_database_values
    ):
        with pytest.raises(ConfigurationError) as failure:
            load_database_settings(two_bad_database_values)
        assert failure.value.field == "DB_POOL_SIZE"

    # Rejects: an implementation that reports the last failing field, or one that
    # reorders fields, in `error.field` while widening the message.

    def test_logging_message_names_every_failing_field(self, two_bad_logging_values):
        with pytest.raises(ConfigurationError) as failure:
            load_logging_settings(two_bad_logging_values)
        message = str(failure.value)
        assert "LOG_LEVEL" in message
        assert "LOG_FORMAT" in message

    # Rejects: a message that names only the first failing field (today's output).

    def test_logging_message_keeps_each_fields_reason(self, two_bad_logging_values):
        with pytest.raises(ConfigurationError) as failure:
            load_logging_settings(two_bad_logging_values)
        message = str(failure.value)
        assert "LOG_LEVEL must be one of DEBUG, INFO, WARNING, ERROR, CRITICAL" in (
            message
        )
        assert re.search(r"LOG_FORMAT .*json", message)

    # Rejects: a message that lists the field names but drops one or both reasons,
    # or pairs a name with the wrong field's reason.

    def test_database_message_names_every_failing_field_with_reason(
        self, two_bad_database_values
    ):
        with pytest.raises(ConfigurationError) as failure:
            load_database_settings(two_bad_database_values)
        message = str(failure.value)
        assert re.search(r"DB_POOL_SIZE .*greater than or equal to 1", message)
        assert re.search(r"DB_MAX_OVERFLOW .*greater than or equal to 0", message)

    # Rejects: a database-model path that still reports only the first field, and a
    # fix applied to the logging model alone.

    def test_a_valid_field_is_not_named_in_the_message(self):
        with pytest.raises(ConfigurationError) as failure:
            load_logging_settings({"LOG_LEVEL": "loud", "LOG_FORMAT": "text"})
        assert "LOG_FORMAT" not in str(failure.value)

    # Rejects: an implementation that lists every field of the model, not only the
    # failing ones.


class TestCleanupTimeoutVariable:
    @pytest.fixture
    def settings_for(self):
        def build(**extra: str) -> DatabaseSettings:
            return load_database_settings(DATABASE_BASE | extra)

        return build

    @pytest.mark.parametrize(
        "extra",
        [
            pytest.param({}, id="absent"),
            pytest.param({"DB_CLEANUP_TIMEOUT_SECONDS": ""}, id="empty-string"),
            pytest.param({"DB_CLEANUP_TIMEOUT_SECONDS": "  "}, id="blank"),
        ],
    )
    def test_default_is_ten_seconds_when_unset(self, settings_for, extra):
        assert settings_for(**extra).cleanup_timeout_seconds == 10.0

    # Rejects: a changed default, or an alias that parses "" / blank instead of
    # treating it as unset (which would raise or yield 0).

    @pytest.mark.parametrize(
        ("text", "seconds"),
        [
            pytest.param("2.5", 2.5, id="fractional"),
            pytest.param("30", 30.0, id="whole-number"),
            pytest.param("0.001", 0.001, id="smallest-positive-boundary"),
        ],
    )
    def test_variable_sets_the_cleanup_timeout(self, settings_for, text, seconds):
        settings = settings_for(DB_CLEANUP_TIMEOUT_SECONDS=text)
        assert settings.cleanup_timeout_seconds == seconds
        assert isinstance(settings.cleanup_timeout_seconds, float)

    # Rejects: the variable being ignored (field stays 10.0), the value being
    # truncated to an integer, or a minimum above zero that refuses 0.001.

    @pytest.mark.parametrize(
        "text",
        [
            pytest.param("0", id="zero"),
            pytest.param("-1", id="negative"),
            pytest.param("soon", id="non-numeric"),
        ],
    )
    def test_invalid_value_names_the_variable(self, settings_for, text):
        with pytest.raises(ConfigurationError) as failure:
            settings_for(DB_CLEANUP_TIMEOUT_SECONDS=text)
        assert failure.value.field == "DB_CLEANUP_TIMEOUT_SECONDS"
        assert "DB_CLEANUP_TIMEOUT_SECONDS" in str(failure.value)

    # Rejects: the variable ignored (no error), a ge=0 bound that accepts zero, a
    # silent fall back to the default, or an error that names the Python
    # attribute name instead of the environment variable.

    @pytest.mark.parametrize(
        "text",
        [
            pytest.param(
                "inf",
                id="infinity",
                marks=pytest.mark.xfail(
                    strict=True,
                    reason="awaiting implementation: the cleanup timeout must be finite",
                ),
            ),
            pytest.param(
                "+inf",
                id="signed-infinity",
                marks=pytest.mark.xfail(
                    strict=True,
                    reason="awaiting implementation: the cleanup timeout must be finite",
                ),
            ),
            pytest.param(
                "1e999",
                id="overflowing-exponent",
                marks=pytest.mark.xfail(
                    strict=True,
                    reason="awaiting implementation: the cleanup timeout must be finite",
                ),
            ),
            pytest.param("-inf", id="negative-infinity"),
            pytest.param("nan", id="not-a-number"),
        ],
    )
    def test_non_finite_value_names_the_variable(self, settings_for, text):
        with pytest.raises(ConfigurationError) as failure:
            settings_for(DB_CLEANUP_TIMEOUT_SECONDS=text)
        assert failure.value.field == "DB_CLEANUP_TIMEOUT_SECONDS"
        assert "DB_CLEANUP_TIMEOUT_SECONDS" in str(failure.value)

    # Rejects: a bare gt=0 bound that accepts "inf", "+inf" and "1e999" (all parse
    # to infinity, silently disabling asyncio.timeout); a finite check applied
    # only to the literal "inf" and not the overflowing exponent; and a check
    # that rejects non-finite values but names the Python attribute or no field.
    # "-inf" and "nan" characterize today's rejection so a loosened bound that
    # let them through would fail.
