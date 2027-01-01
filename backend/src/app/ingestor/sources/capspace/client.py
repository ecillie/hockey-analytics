"""Run CapSpace contract ingestion and load its stored summaries."""

from app.ingestor.pipeline.contracts.domain import (
    CurrentContractOptions,
    HistoricalContractOptions,
)
from app.ingestor.pipeline.contracts.policy import find_option_violation
from app.ingestor.pipeline.contracts.repository import (
    ContextualContractRepositoryFactory,
    ContractRepositoryFactory,
)
from app.ingestor.pipeline.contracts.repository import (
    load_coverage_report as coverage_report,
)
from app.ingestor.pipeline.contracts.repository import (
    load_current_contract_summary as load_current_contract_snapshot,
)
from app.ingestor.pipeline.contracts.repository.http import (
    BorrowedProfileSessionFactory,
    ProfileSession,
    ProfileSessionFactory,
    SynchronizedProfileSession,
    open_profile_session,
)
from app.ingestor.pipeline.contracts.services import (
    HistoricalContractService,
    ProfileFetcher,
)
from app.ingestor.pipeline.errors import MissingSourceSnapshotError
from app.ingestor.pipeline.landing import force_reload, force_reload_enabled
from app.ingestor.pipeline.tracking.domain import IngestionContext
from app.ingestor.pipeline.tracking.ingestion_tracking import tracked_ingestion
from app.ingestor.pipeline.util import (
    parse_season_start_year as current_season_start_year,
)
from app.ingestor.sources.capspace.rules import (
    CAPSPACE_SOURCE,
    DEFAULT_BATCH_SIZE,
    DEFAULT_FIRST_SEASON,
    DEFAULT_LAST_SEASON,
    build_current_selection,
    find_profile_failure_violation,
)


def run_contract_sync(
    session: ProfileSession | None,
    *,
    dry_run: bool,
    first_season: int = DEFAULT_FIRST_SEASON,
    last_season: int = DEFAULT_LAST_SEASON,
    limit: int | None = None,
    workers: int = HistoricalContractOptions().workers,
    batch_size: int = DEFAULT_BATCH_SIZE,
    player_id: int | None = None,
    nhl_id: str | None = None,
    force: bool = False,
    context: IngestionContext | None = None,
) -> dict[str, int]:
    options = HistoricalContractOptions(
        first_season=first_season,
        last_season=last_season,
        limit=limit,
        workers=workers,
        batch_size=batch_size,
        player_id=player_id,
        nhl_id=nhl_id,
        force=force,
    )
    if violation := find_option_violation(options):
        raise violation
    return run_historical_contracts(
        session, options=options, dry_run=dry_run, context=context
    )


def run_historical_contracts(
    session: ProfileSession | None,
    *,
    options: HistoricalContractOptions,
    dry_run: bool,
    repository_factory: ContractRepositoryFactory | None = None,
    context: IngestionContext | None = None,
) -> dict[str, int]:
    if violation := find_option_violation(options):
        raise violation
    session_factory: ProfileSessionFactory = open_profile_session
    if session is not None:
        session_factory = BorrowedProfileSessionFactory(
            session=SynchronizedProfileSession(session=session)
        )
    service = HistoricalContractService(
        repository_factory=ContextualContractRepositoryFactory(context=context)
        if repository_factory is None
        else repository_factory,
        fetcher=ProfileFetcher(session_factory=session_factory, context=context),
        context=context,
    )
    return service.run(options, dry_run=dry_run)


@tracked_ingestion(CAPSPACE_SOURCE, "populate_historical_contracts")
def track_historical_contracts(
    session: ProfileSession | None,
    options: HistoricalContractOptions,
    *,
    context: IngestionContext | None = None,
) -> dict[str, int]:
    # An outer forced run stays forced when these options do not ask for it.
    with force_reload(options.force or force_reload_enabled.get()):
        return run_historical_contracts(
            session, options=options, dry_run=False, context=context
        )


def ingest_historical_contracts(
    session: ProfileSession | None = None,
    *,
    first_season: int = DEFAULT_FIRST_SEASON,
    last_season: int = DEFAULT_LAST_SEASON,
    limit: int | None = None,
    workers: int = HistoricalContractOptions().workers,
    batch_size: int = DEFAULT_BATCH_SIZE,
    player_id: int | None = None,
    nhl_id: str | None = None,
    force: bool = False,
    context: IngestionContext | None = None,
) -> dict[str, int]:
    options = HistoricalContractOptions(
        first_season=first_season,
        last_season=last_season,
        limit=limit,
        workers=workers,
        batch_size=batch_size,
        player_id=player_id,
        nhl_id=nhl_id,
        force=force,
    )
    if violation := find_option_violation(options):
        raise violation
    return track_historical_contracts(session, options, context=context)


def preview_historical_contracts(
    session: ProfileSession | None = None,
    *,
    first_season: int = DEFAULT_FIRST_SEASON,
    last_season: int = DEFAULT_LAST_SEASON,
    limit: int | None = None,
    workers: int = HistoricalContractOptions().workers,
    batch_size: int = DEFAULT_BATCH_SIZE,
    player_id: int | None = None,
    nhl_id: str | None = None,
    force: bool = False,
    context: IngestionContext | None = None,
) -> dict[str, int]:
    return run_contract_sync(
        session,
        dry_run=True,
        first_season=first_season,
        last_season=last_season,
        limit=limit,
        workers=workers,
        batch_size=batch_size,
        player_id=player_id,
        nhl_id=nhl_id,
        force=force,
        context=context,
    )


@tracked_ingestion(CAPSPACE_SOURCE, "ingest_current_contracts")
def track_current_contracts(
    session: ProfileSession | None,
    options: CurrentContractOptions,
    *,
    context: IngestionContext | None = None,
) -> dict[str, int]:
    selection = build_current_selection(options)
    if violation := find_option_violation(selection):
        raise violation
    summary = run_historical_contracts(
        session, options=selection, dry_run=False, context=context
    )
    if violation := find_profile_failure_violation(
        summary, options.maximum_profile_failure_ratio
    ):
        raise violation
    return summary


def ingest_current_contracts(
    session: ProfileSession | None = None,
    *,
    season: int | None = None,
    horizon_years: int = CurrentContractOptions(season=0).horizon_years,
    workers: int = CurrentContractOptions(season=0).workers,
    batch_size: int = CurrentContractOptions(season=0).batch_size,
    context: IngestionContext | None = None,
) -> dict[str, int]:
    options = CurrentContractOptions(
        season=current_season_start_year() if season is None else season,
        horizon_years=horizon_years,
        workers=workers,
        batch_size=batch_size,
    )
    return track_current_contracts(session, options, context=context)


def load_current_contract_summary(*, season: int | None = None) -> dict[str, int]:
    resolved = current_season_start_year() if season is None else season
    summary = load_current_contract_snapshot(season=resolved)
    if summary["contracts"] == 0:
        raise MissingSourceSnapshotError(source="CapSpace")
    return summary


def load_historical_contract_summary() -> dict[str, object]:
    report = coverage_report()
    report.update(
        {
            "cached": 1,
            "records_read": report["total_player_seasons"],
            "records_created": 0,
            "records_updated": 0,
            "records_skipped": 0,
        }
    )
    return report
