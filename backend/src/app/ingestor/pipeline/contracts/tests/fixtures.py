"""Immutable saved-response clients for contract source tests."""

from collections.abc import Mapping
from dataclasses import dataclass
import requests
from pathlib import Path
import pytest
from sqlalchemy import func, select
from app.util.config import AppEnvironment, DatabaseSettings
from app.db.database import open_database_resources
from app.db.models import DataSource


@dataclass(slots=True, kw_only=True, frozen=True)
class SavedResponse:
    status_code: int
    headers: Mapping[str, str]
    text: str
    url: str

    @property
    def content(self) -> bytes:
        return self.text.encode()

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


@dataclass(slots=True, kw_only=True, frozen=True)
class SavedSession:
    response: SavedResponse

    def get(self, url: str, *, timeout: float) -> SavedResponse:
        return self.response


def read_contract_fixture(name: str) -> str:
    return (
        Path(__file__)
        .resolve()
        .parents[7]
        .joinpath("tests", "backend", "fixtures", "ingestion", name)
    ).read_text(encoding="utf-8")


@pytest.fixture()
def raw_storage(monkeypatch, tmp_path) -> Path:
    """A local storage root, which every run that saves lands its pages in."""
    monkeypatch.delenv("TRADEVALUE_STORAGE_BACKEND", raising=False)
    monkeypatch.setenv("TRADEVALUE_STORAGE_ROOT", str(tmp_path))
    return tmp_path


@pytest.fixture()
def database(disposable_database_url):
    settings = DatabaseSettings(
        environment=AppEnvironment.DEV, database_url=disposable_database_url
    )
    with open_database_resources(settings) as resources:
        engine = resources.engine
        with engine.begin() as connection:
            if (
                connection.execute(
                    select(func.to_regclass("public.players"))
                ).scalar_one()
                is None
            ):
                raise pytest.skip.Exception(
                    "the disposable database has not been migrated"
                )
            if (
                connection.execute(
                    select(func.to_regclass("public.source_records"))
                ).scalar_one()
                is None
            ):
                raise pytest.skip.Exception(
                    "the disposable database has not been migrated"
                )
            has_capspace = connection.execute(
                select(func.count())
                .select_from(DataSource)
                .where(DataSource.code == "capspace")
            ).scalar_one()
            if has_capspace == 0:
                raise pytest.skip.Exception(
                    "the disposable database has not been upgraded to the CapSpace migration"
                )
            connection.exec_driver_sql(
                "TRUNCATE teams, players, ingestion_runs RESTART IDENTITY CASCADE"
            )

        yield engine
