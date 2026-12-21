"""create_app takes one shape of database settings: a zero-argument factory."""

import os
from collections.abc import Callable, Iterator, Mapping
from functools import partial
from types import FunctionType
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

import app.main
import app.util.config
from app.database import DatabaseResources
from app.main import create_app, create_runtime_app
from app.util.config import AppEnvironment, ConfigurationError, DatabaseSettings
from app.util.environment import load_database_settings
from app.util.tests.resources import open_sqlite_engine

pytestmark = pytest.mark.unit

AWAITING = pytest.mark.xfail(
    strict=True,
    reason="awaiting implementation: create_app database_settings is not yet a "
    "zero-argument factory called at lifespan startup",
)

# ty sees the current signature; this alias keeps the new keyword shape callable.
build_app: Callable[..., FastAPI] = create_app


def fixed_settings() -> DatabaseSettings:
    return DatabaseSettings(environment=AppEnvironment.DEV, database_url="sqlite://")


class SettingsFactory:
    """Records calls and returns one DatabaseSettings per call."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> DatabaseSettings:
        self.calls += 1
        return fixed_settings()


class FailingFactory:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> DatabaseSettings:
        self.calls += 1
        raise ConfigurationError(field="DB_PORT", reason="must be an integer")


class ResourceRecorder:
    """Behavioral fake resource factory over an in-memory engine."""

    def __init__(self, resources: DatabaseResources) -> None:
        self.resources = resources
        self.received: list[DatabaseSettings] = []

    def __call__(self, settings: DatabaseSettings) -> DatabaseResources:
        self.received.append(settings)
        return self.resources


@pytest.fixture
def recorder() -> Iterator[ResourceRecorder]:
    with open_sqlite_engine() as engine:
        yield ResourceRecorder(
            DatabaseResources(engine=engine, sessions=sessionmaker(bind=engine))
        )


class TestFactoryTiming:
    def test_construction_does_not_call_the_factory(self, recorder):
        # Passes today (the argument is stored, never called): a regression guard.
        # Rejects: a factory (or load_database_settings) called while building the app.
        factory = SettingsFactory()
        build_app(database_settings=factory, resource_factory=recorder)
        assert factory.calls == 0
        assert recorder.received == []

    @AWAITING
    def test_lifespan_entry_calls_the_factory_once_and_hands_its_result_on(
        self, recorder
    ):
        # Rejects: a factory called twice, lazily on first request, or never, and a
        # result that is not the object handed to resource_factory.
        factory = SettingsFactory()
        application = build_app(database_settings=factory, resource_factory=recorder)
        with TestClient(application) as client:
            assert factory.calls == 1
            assert len(recorder.received) == 1
            assert recorder.received[0].database_url.get_secret_value() == "sqlite://"
            client.get("/api/health")
            assert factory.calls == 1
        assert factory.calls == 1

    @AWAITING
    def test_database_resources_live_only_during_the_lifespan(self, recorder):
        # Rejects: resources left on application.state after shutdown.
        application = build_app(
            database_settings=fixed_settings, resource_factory=recorder
        )
        with TestClient(application):
            assert application.state.database is recorder.resources
        assert application.state.database is None

    @AWAITING
    def test_each_app_instance_calls_its_own_factory(self, recorder):
        # Rejects: a factory result cached across app instances.
        first, second = SettingsFactory(), SettingsFactory()
        for factory in (first, second):
            with TestClient(
                build_app(database_settings=factory, resource_factory=recorder)
            ):
                pass
        assert (first.calls, second.calls) == (1, 1)
        assert len(recorder.received) == 2
        assert recorder.received[0] is not recorder.received[1]

    @AWAITING
    def test_functools_partial_factory_is_accepted(self, recorder):
        # Rejects: an implementation that demands a plain function or a named type.
        application = build_app(
            database_settings=partial(
                load_database_settings, {"ENV": "dev", "DATABASE_URL": "sqlite://"}
            ),
            resource_factory=recorder,
        )
        with TestClient(application):
            assert len(recorder.received) == 1
            assert recorder.received[0].environment is AppEnvironment.DEV


class TestFactoryFailure:
    @AWAITING
    def test_bad_setting_fails_startup_not_construction(self, recorder):
        # Rejects: validation at construction, the error swallowed, or converted to
        # a generic error that loses the variable name.
        factory = FailingFactory()
        application = build_app(database_settings=factory, resource_factory=recorder)
        assert factory.calls == 0
        with pytest.raises(ConfigurationError, match="DB_PORT") as raised:
            TestClient(application).__enter__()
        assert raised.value.field == "DB_PORT"
        assert factory.calls == 1
        assert recorder.received == []
        assert application.state.database is None


class TestNoDatabaseSettings:
    def test_none_starts_and_stops_without_resource_factory(self, recorder):
        # Characterization. Rejects: an implementation calling resource_factory (or
        # a default factory) when no database settings were given.
        application = build_app(resource_factory=recorder)
        with TestClient(application):
            assert not getattr(application.state, "database", None)
        assert recorder.received == []
        assert not getattr(application.state, "database", None)


@pytest.fixture
def invalid_port_environment(monkeypatch, isolate_command_logging) -> None:
    for name in list(os.environ):
        if name.startswith("DB_") or name.endswith("DATABASE_URL"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("ENV", "dev")
    monkeypatch.setenv("DB_USER", "tradevalue_user")
    monkeypatch.setenv("DB_NAME", "tradevalue_test_runtime")
    monkeypatch.setenv("DB_PORT", "abc")
    monkeypatch.setenv("TRADEVALUE_ENV_FILE", "/dev/null")


class TestRuntimeApp:
    def test_invalid_database_setting_fails_startup_not_construction(
        self, invalid_port_environment
    ):
        # Characterization: holds today through DatabaseEnvironment. Rejects: eager
        # validation in create_runtime_app, or startup failure that hides DB_PORT.
        application = create_runtime_app()
        with pytest.raises(ConfigurationError, match="DB_PORT"):
            TestClient(application).__enter__()

    @AWAITING
    def test_runtime_app_passes_the_environment_loader_itself(
        self, invalid_port_environment
    ):
        # Rejects: a copy of the environment captured at construction (a snapshot
        # wrapper or partial over values) instead of the zero-argument loader.
        captured: list[Mapping[str, object]] = []

        def capture(*args, **kwargs) -> FastAPI:
            captured.append(kwargs)
            return FastAPI()

        with patch("app.main.create_app", capture):
            create_runtime_app()
        assert captured[0]["database_settings"] is load_database_settings

    @AWAITING
    def test_runtime_app_retains_no_copy_of_the_process_environment(
        self, invalid_port_environment, monkeypatch
    ):
        # Rejects: a frozen environment snapshot kept in the app, its lifespan
        # closure or a partial.
        marker = "SEKRET-env-value"
        monkeypatch.setenv("UNRELATED_SECRET_VARIABLE", marker)
        application = create_runtime_app()
        roots = [vars(application.state), application.router.lifespan_context]
        holders = [
            item
            for root in roots
            for item in reachable(root)
            if isinstance(item, str) and marker in item
        ]
        assert holders == []


def reachable(root: object) -> Iterator[object]:
    """Objects reachable through containers, partials and function closures."""
    pending = [root]
    seen: set[int] = set()
    while pending:
        item = pending.pop()
        if id(item) in seen:
            continue
        seen.add(id(item))
        yield item
        if isinstance(item, Mapping):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, (list, tuple, set, frozenset)):
            pending.extend(item)
        elif isinstance(item, partial):
            pending.extend([item.func, *item.args, item.keywords])
        elif isinstance(item, FunctionType):
            pending.extend(cell.cell_contents for cell in item.__closure__ or ())
            pending.extend(vars(item).values())
        elif hasattr(item, "__dict__") and not isinstance(item, type):
            pending.extend(vars(item).values())
        slots = getattr(type(item), "__slots__", ())
        if not isinstance(slots, str):
            pending.extend(getattr(item, name) for name in slots if hasattr(item, name))


class TestRemovedEnvironmentTypes:
    @pytest.fixture(
        params=["DatabaseEnvironment", "EnvironmentSnapshot"],
    )
    def name(self, request):
        return request.param

    @AWAITING
    def test_environment_carriers_no_longer_exist(self, name):
        # Rejects: leaving the old carrier types in app.util.config as a second shape.
        assert not hasattr(app.util.config, name)
