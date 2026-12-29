"""Schema-native ingestion for the TradeValue data sources.

The older scripts in this directory target a retired ORM schema.  This module
loads the same sources directly into the migrated database schema and keeps
each source stage transactional and repeatable.
"""

import logging
from collections.abc import Generator, Mapping
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN
from pathlib import Path
from typing import Iterable

import requests
from app.ingestor.pipeline.util import serialize_summary
from app.ingestor.pipeline.errors import (
    MissingSourceSnapshotError as MissingSourceSnapshotError,
)
from app.ingestor.pipeline.errors import (
    MoneyPuckRefreshFailed,
    PlayerKindViolation,
)
from app.db.database import (
    DatabaseConnectionTransactionFactory,
    open_database_connection_transaction,
    init_db,
)
from app.db.database import open_database_cursor as open_database_cursor
from app.util.environment import load_ingestion_settings
from app.ingestor.sources.capspace import client as capspace_client
from app.ingestor.sources.capwages.persist import (
    ContextualActiveRepositoryFactory,
    load_capwages_summary as load_capwages_summary,
)
from app.ingestor.sources.capwages.client import (
    ActiveContractService,
)
from app.ingestor.pipeline.contracts.repository.http import (
    ActiveProfileSession,
    ActiveSessionFactory,
    BorrowedActiveSessionFactory,
    SynchronizedActiveSession,
    open_active_session,
)
from app.ingestor.pipeline.contracts.domain import ActiveContractOptions
from app.ingestor.pipeline.contracts.policy import (
    find_active_option_violation,
)
from app.ingestor.pipeline.contracts.util import parse_money_cents
from app.ingestor.pipeline.landing import RawLandingError, RawLandingIncomplete
from app.ingestor.pipeline.tracking.errors import (
    ConcurrentIngestionError,
    IngestionBatchError,
)
from app.ingestor.pipeline.tracking.ingestion_tracking import tracked_ingestion
from app.ingestor.pipeline.tracking.domain import IngestionContext
from app.ingestor.pipeline.tracking.services import build_ingestion_context
from app.util.observability.domain import InvocationContext
from app.util.cleanup import complete_cleanup
from app.ingestor.pipeline.domain import (
    DataQualityReport as DataQualityReport,
)
from app.ingestor.pipeline.domain import (
    PlayerKind,
)
from app.ingestor.pipeline.errors import (
    IngestionValidationError as IngestionValidationError,
)
from app.ingestor.pipeline.repository.http import (
    SessionSourceClient,
    SourceClient,
    SourceSession,
    SynchronizedSourceClient,
    open_source_client as open_source_client,
    ContextualSourceClientFactory,
)
from app.ingestor.pipeline.repository.http import (
    open_http_session as http_session,
)
from app.ingestor.sources.moneypuck.rules import (
    MoneyPuckOptions,
)
from app.ingestor.sources.moneypuck.persist import (
    PostgresMoneyPuckRepository,
)
from app.ingestor.sources.moneypuck.client import (
    MoneyPuckRepository,
    MoneyPuckService,
)
from app.ingestor.sources.nhl.stats.rules import (
    NhlStatsOptions,
    StatsJob,
)
from app.ingestor.sources.nhl.stats.persist import (
    PostgresNhlStatsRepository,
)
from app.ingestor.sources.nhl.stats.client import (
    NhlStatsRepository,
    NhlStatsService,
    SourceClientFactory,
    fetch_stats_pages,
)
from app.ingestor.pipeline.policy import (
    find_quality_violation,
    RowPolicy,
    find_stat_violation,
    validate_rows,
)
from app.ingestor.sources.nhl.rosters.rules import (
    NhlRosterOptions,
)
from app.ingestor.sources.nhl.rosters.persist import (
    PostgresNhlRosterRepository,
)
from app.ingestor.sources.nhl.rosters.client import (
    NhlRosterRepository,
    NhlRosterService,
)
from app.ingestor.sources.nhl.schedule.rules import (
    ScheduleOptions,
)
from app.ingestor.sources.nhl.schedule.persist import (
    PostgresScheduleRepository,
)
from app.ingestor.sources.nhl.schedule.client import (
    ScheduleRepository,
    ScheduleService,
)
from app.ingestor.pipeline.util import (
    parse_season_start_year as _season_start_year,
)

LOGGER = logging.getLogger(__name__)
RECONCILIATION_POLICY = "retain_missing"


def parse_legacy_money_cents(value: object) -> int | None:
    return parse_money_cents(value, rounding=ROUND_HALF_EVEN)


def ingest_capwages(
    session: ActiveProfileSession | None = None,
    *,
    minimum_players: int = 500,
    minimum_profile_success_ratio: float = 0.98,
    context: IngestionContext | None = None,
) -> dict[str, int | str]:
    options = ActiveContractOptions(
        minimum_players=minimum_players,
        minimum_profile_success_ratio=minimum_profile_success_ratio,
    )
    if violation := find_active_option_violation(options):
        raise violation
    return track_active_contracts(session, options, context=context)


@tracked_ingestion("capwages", "ingest_capwages")
def track_active_contracts(
    session: ActiveProfileSession | None,
    options: ActiveContractOptions,
    *,
    context: IngestionContext | None = None,
) -> dict[str, int | str]:
    session_factory: ActiveSessionFactory = open_active_session
    if session is not None:
        session_factory = BorrowedActiveSessionFactory(
            session=SynchronizedActiveSession(session=session)
        )
    return ActiveContractService(
        session_factory=session_factory,
        repository_factory=ContextualActiveRepositoryFactory(context=context),
        context=context,
    ).run(options)


def validate_and_deduplicate_rows(
    rows: Iterable[Mapping[str, object]],
    *,
    source: str,
    required_fields: Iterable[str],
    grain_fields: Iterable[str],
    season_field: str = "season",
    expected_seasons: Iterable[int] | None = None,
    integer_fields: Iterable[str] = (),
    numeric_fields: Iterable[str] = (),
) -> tuple[list[dict[str, object]], DataQualityReport]:
    valid, report = validate_rows(
        rows,
        RowPolicy(
            source=source,
            required_fields=tuple(required_fields),
            grain_fields=tuple(grain_fields),
            season_field=season_field,
            expected_seasons=()
            if expected_seasons is None
            else tuple(expected_seasons),
            integer_fields=frozenset(integer_fields),
            numeric_fields=frozenset(numeric_fields),
        ),
    )
    return list(valid), report


def enforce_quality_thresholds(
    report: DataQualityReport, *, minimum_rows: int, maximum_duplicate_ratio: float
) -> None:
    if violation := find_quality_violation(
        report,
        minimum_rows=minimum_rows,
        maximum_duplicate_ratio=maximum_duplicate_ratio,
    ):
        raise violation


def validate_stat_invariants(
    kind: str, row: Mapping[str, object], *, source: str
) -> None:
    try:
        selected = PlayerKind(kind)
    except ValueError as error:
        raise PlayerKindViolation(kind=kind) from error
    if violation := find_stat_violation(selected, row, source=source):
        raise violation


def build_moneypuck_options(
    *,
    latest_season: int | None = None,
    expected_seasons: tuple[int, ...] | None = None,
    minimum_rows_per_kind: int = 100,
    maximum_duplicate_ratio: float = 0.01,
) -> MoneyPuckOptions:
    configured = load_ingestion_settings().data_dir
    data_dir = (
        Path(__file__).resolve().parents[3].joinpath("data")
        if configured is None
        else configured
    )
    return MoneyPuckOptions(
        skater_file=data_dir.joinpath("skater advanced", "skaters_2008_to_2024.csv"),
        goalie_file=data_dir.joinpath("goalie_advanced", "goalies_2008_to_2024.csv"),
        latest_season=_season_start_year() if latest_season is None else latest_season,
        expected_seasons=expected_seasons,
        minimum_rows_per_kind=minimum_rows_per_kind,
        maximum_duplicate_ratio=maximum_duplicate_ratio,
    )


@tracked_ingestion("moneypuck")
def ingest_moneypuck(
    session: SourceSession,
    *,
    latest_season: int | None = None,
    expected_seasons: tuple[int, ...] | None = None,
    minimum_rows_per_kind: int = 100,
    maximum_duplicate_ratio: float = 0.01,
    options: MoneyPuckOptions | None = None,
    repository: MoneyPuckRepository | None = None,
    context: IngestionContext | None = None,
) -> dict[str, int | str | list[str]]:
    options = (
        build_moneypuck_options(
            latest_season=latest_season,
            expected_seasons=expected_seasons,
            minimum_rows_per_kind=minimum_rows_per_kind,
            maximum_duplicate_ratio=maximum_duplicate_ratio,
        )
        if options is None
        else options
    )
    repository = (
        PostgresMoneyPuckRepository(
            transaction=DatabaseConnectionTransactionFactory(
                transaction=open_database_connection_transaction, context=context
            )
        )
        if repository is None
        else repository
    )
    return serialize_summary(
        MoneyPuckService(
            client=SessionSourceClient(session=session, context=context),
            repository=repository,
            options=options,
            context=context,
        ).ingest()
    )


@tracked_ingestion("nhl")
def ingest_nhl_rosters(
    session: SourceSession,
    *,
    minimum_teams: int = 30,
    minimum_active_players: int = 500,
    season_start_year: int | None = None,
    repository: NhlRosterRepository | None = None,
    context: IngestionContext | None = None,
) -> dict[str, int | str | list[str]]:
    repository = (
        PostgresNhlRosterRepository(
            transaction=DatabaseConnectionTransactionFactory(
                transaction=open_database_connection_transaction, context=context
            )
        )
        if repository is None
        else repository
    )
    options = NhlRosterOptions(
        season=_season_start_year() if season_start_year is None else season_start_year,
        minimum_teams=minimum_teams,
        minimum_active_players=minimum_active_players,
    )
    return serialize_summary(
        NhlRosterService(
            client=SessionSourceClient(session=session, context=context),
            repository=repository,
            options=options,
            context=context,
        ).ingest()
    )


def fetch_nhl_stats_pages(
    session: SourceSession, endpoint: str, season: int, game_type: int
) -> list[dict[str, object]]:
    return list(
        fetch_stats_pages(
            SessionSourceClient(session=session),
            StatsJob(kind=PlayerKind(endpoint), season=season, game_type=game_type),
        )
    )


@tracked_ingestion("nhl")
def ingest_nhl_stats(
    session: SourceSession | None = None,
    first_season: int = 2008,
    last_season: int = 2025,
    *,
    client_factory: SourceClientFactory | None = None,
    repository: NhlStatsRepository | None = None,
    options: NhlStatsOptions | None = None,
    context: IngestionContext | None = None,
) -> dict[str, int | str | list[str]]:
    options = (
        NhlStatsOptions(first_season=first_season, last_season=last_season)
        if options is None
        else options
    )
    repository = (
        PostgresNhlStatsRepository(
            transaction=DatabaseConnectionTransactionFactory(
                transaction=open_database_connection_transaction, context=context
            )
        )
        if repository is None
        else repository
    )
    if client_factory is None:
        client_factory = (
            ContextualSourceClientFactory(context=context)
            if session is None
            else BorrowedSourceClientFactory(
                client=SynchronizedSourceClient(
                    client=SessionSourceClient(session=session, context=context)
                )
            )
        )
    return serialize_summary(
        NhlStatsService(
            client_factory=client_factory,
            repository=repository,
            options=options,
            context=context,
        ).ingest()
    )


@dataclass(slots=True, kw_only=True, frozen=True)
class BorrowedSourceClientFactory:
    client: SourceClient

    def __call__(self) -> AbstractContextManager[SourceClient]:
        return nullcontext(self.client)


@tracked_ingestion("nhl")
def ingest_schedule(
    session: SourceSession,
    season: int = 2026,
    *,
    minimum_games: int = 100,
    repository: ScheduleRepository | None = None,
    context: IngestionContext | None = None,
) -> dict[str, int | str | list[str]]:
    repository = (
        PostgresScheduleRepository(
            transaction=DatabaseConnectionTransactionFactory(
                transaction=open_database_connection_transaction, context=context
            )
        )
        if repository is None
        else repository
    )
    return serialize_summary(
        ScheduleService(
            client=SessionSourceClient(session=session, context=context),
            repository=repository,
            options=ScheduleOptions(season=season, minimum_games=minimum_games),
            context=context,
        ).ingest()
    )


def log_source_unavailable(
    exc: BaseException, context: IngestionContext | None
) -> None:
    """Record why a source refresh failed before the run carries on.

    A later step, such as a snapshot fallback with no snapshot, can itself fail,
    and that error would otherwise replace this one as the only exception the
    command reports.
    """
    fields: dict[str, object] = {"event": "ingestion.source_unavailable"}
    response = getattr(exc, "response", None)
    if isinstance(exc, requests.HTTPError) and response is not None:
        fields["status"] = response.status_code
    LOGGER.warning(
        "Source refresh unavailable",
        exc_info=exc,
        extra=({} if context is None else context.fields) | fields,
    )


def is_landing_failure(error: BaseException) -> bool:
    """A batched stage reports the storage failure inside its own batch error."""
    cause = error.failure if isinstance(error, IngestionBatchError) else error
    return isinstance(cause, RawLandingError)


@contextmanager
def contain_landing_failure(
    failures: list[RuntimeError], context: IngestionContext | None
) -> Generator[None]:
    """Keep a storage failure to the source that hit it."""
    try:
        yield
    except RuntimeError as error:
        if not is_landing_failure(error):
            raise
        log_source_unavailable(error, context)
        failures.append(error)


def run_all(
    *,
    context: InvocationContext | None = None,
    moneypuck_season: int | None = None,
) -> dict[str, Mapping[str, object]]:
    init_db()
    session = http_session()
    primary: BaseException | None = None
    try:
        results: dict[str, Mapping[str, object]] = {}
        landing_failures: list[RuntimeError] = []
        moneypuck_context = build_ingestion_context(
            context, source="moneypuck", stage="ingest_moneypuck"
        )
        moneypuck_failure: Exception | None = None
        with contain_landing_failure(landing_failures, moneypuck_context):
            try:
                results["moneypuck"] = ingest_moneypuck(
                    session, latest_season=moneypuck_season, context=moneypuck_context
                )
            except ConcurrentIngestionError:
                raise
            except (
                requests.RequestException,
                RuntimeError,
                IngestionValidationError,
            ) as exc:
                if is_landing_failure(exc):
                    raise
                log_source_unavailable(exc, moneypuck_context)
                moneypuck_failure = exc
        rosters_context = build_ingestion_context(
            context, source="nhl", stage="ingest_nhl_rosters"
        )
        with contain_landing_failure(landing_failures, rosters_context):
            results["nhl_rosters"] = ingest_nhl_rosters(
                session, context=rosters_context
            )
        stats_context = build_ingestion_context(
            context, source="nhl", stage="ingest_nhl_stats"
        )
        with contain_landing_failure(landing_failures, stats_context):
            results["nhl_stats"] = ingest_nhl_stats(context=stats_context)
        current_context = build_ingestion_context(
            context, source="capspace", stage="ingest_current_contracts"
        )
        with contain_landing_failure(landing_failures, current_context):
            try:
                results["current_contracts"] = capspace_client.ingest_current_contracts(
                    context=current_context
                )
            except (
                requests.RequestException,
                RuntimeError,
                IngestionValidationError,
            ) as exc:
                if is_landing_failure(exc):
                    raise
                log_source_unavailable(exc, current_context)
                results["current_contracts"] = (
                    capspace_client.load_current_contract_summary()
                )
                LOGGER.warning(
                    "Current contract refresh unavailable; retained last-good database snapshot: %s",
                    exc,
                    extra=({} if current_context is None else current_context.fields)
                    | {"event": "ingestion.snapshot_retained"},
                )
        historical_context = build_ingestion_context(
            context, source="capspace", stage="populate_historical_contracts"
        )
        with contain_landing_failure(landing_failures, historical_context):
            try:
                results["historical_contracts"] = (
                    capspace_client.ingest_historical_contracts(
                        context=historical_context
                    )
                )
            except (
                requests.RequestException,
                RuntimeError,
                IngestionValidationError,
            ) as exc:
                if is_landing_failure(exc):
                    raise
                log_source_unavailable(exc, historical_context)
                results["historical_contracts"] = (
                    capspace_client.load_historical_contract_summary()
                )
                LOGGER.warning(
                    "Historical contract refresh unavailable; retained last-good snapshot: %s",
                    exc,
                    extra=(
                        {} if historical_context is None else historical_context.fields
                    )
                    | {"event": "ingestion.snapshot_retained"},
                )
        schedule_context = build_ingestion_context(
            context, source="nhl", stage="ingest_schedule"
        )
        with contain_landing_failure(landing_failures, schedule_context):
            results["schedule"] = ingest_schedule(session, context=schedule_context)
        if moneypuck_failure is not None:
            raise MoneyPuckRefreshFailed(results=results) from moneypuck_failure
        if landing_failures:
            raise RawLandingIncomplete(results=results) from landing_failures[0]
        return results
    except BaseException as failure:
        primary = failure
        raise
    finally:
        complete_cleanup((session.close,), primary)


existing_capwages_summary = load_capwages_summary
default_moneypuck_options = build_moneypuck_options


_money_cents = parse_legacy_money_cents
_nhl_stats_pages = fetch_nhl_stats_pages
