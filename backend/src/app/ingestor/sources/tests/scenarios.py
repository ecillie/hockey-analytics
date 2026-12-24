"""Frozen collaborator bundles for scenarios that name a source."""

from dataclasses import dataclass
from sqlalchemy import Engine
from app.ingestor.pipeline.domain import MoneyPuckSummary
from app.ingestor.sources.moneypuck.domain import (
    MoneyPuckSnapshot,
)
from app.ingestor.sources.nhl.stats.rules import (
    NhlStatsSnapshot,
)
from app.ingestor.sources.nhl.stats.persist import (
    PostgresNhlStatsRepository,
)
from typing import Literal, TypedDict
from app.ingestor.sources.moneypuck.repository import (
    PostgresMoneyPuckRepository,
)


@dataclass(slots=True, kw_only=True, frozen=True)
class IdentityPersistence:
    moneypuck: MoneyPuckSnapshot
    nhl: NhlStatsSnapshot
    expected_puck_hash: str
    expected_nhl_hash: str
    advanced_table: str
    basic_table: str


@dataclass(slots=True, kw_only=True, frozen=True)
class IdentityRepositories:
    moneypuck: PostgresMoneyPuckRepository
    nhl: PostgresNhlStatsRepository


type RetainedStage = Literal["capwages", "historical", "moneypuck"]


@dataclass(slots=True, kw_only=True, frozen=True)
class RetainedStageScenario:
    failed_stage: RetainedStage
    events: list[str]


@dataclass(slots=True, kw_only=True, frozen=True)
class RetainedMoneyPuckScenario:
    database: Engine
    first: MoneyPuckSummary
    second: MoneyPuckSummary


class MoneyPuckFixtureOptions(TypedDict):
    expected_seasons: tuple[int, ...]
    minimum_rows_per_kind: int
    maximum_duplicate_ratio: float
