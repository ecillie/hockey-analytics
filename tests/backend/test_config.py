"""Configuration precedence, escaping, and validation at explicit boundaries."""

import pytest
from pydantic import ValidationError

from app.util.config import (
    ApiSettings,
    AppEnvironment,
    ConfigurationError,
    DatabaseSettings,
    get_api_settings,
    get_database_settings,
)


class TestDatabaseSettings:
    @pytest.fixture
    def url_settings(self):
        return get_database_settings(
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
        return get_database_settings(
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
        return get_database_settings(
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
            get_database_settings(environment)


class TestApiSettings:
    pattern = r"^https://trade-[a-z0-9-]+\.azurestaticapps\.net$"

    @pytest.fixture
    def cors_settings(self):
        return get_api_settings(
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
        return get_api_settings(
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
            get_database_settings(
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
