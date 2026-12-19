"""Bounded NHL fetching and validation, separated from SQL writes."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import AbstractContextManager
from dataclasses import dataclass
from itertools import product
from typing import Protocol, runtime_checkable
from dataclasses import replace
from app.ScriptingFiles.FullDataScript.tracking.domain import IngestionContext
from app.ScriptingFiles.FullDataScript.tracking.services import (
    report_ingestion_progress,
)
from app.shared.observability.domain import LogLevel

from app.ScriptingFiles.FullDataScript.source_ingestion.domain import (
    NhlStatsSummary,
    PlayerKind,
    Player,
    RosterPlayer,
    RosterSummary,
    StatRow,
    StatLayout,
    Team,
)
from app.ScriptingFiles.FullDataScript.source_ingestion.errors import (
    PaginationViolation,
    PayloadViolation,
)
from app.ScriptingFiles.FullDataScript.source_ingestion.repository.http import (
    SourceClient,
)
from app.ScriptingFiles.FullDataScript.source_ingestion.domain import select_stat_layout
from app.ScriptingFiles.FullDataScript.source_ingestion.nhl.domain import (
    NhlRosterOptions,
    NhlRosterSnapshot,
    NhlStatsOptions,
    NhlStatsSnapshot,
    StatsJob,
)
from app.ScriptingFiles.FullDataScript.source_ingestion.nhl.policy import (
    NhlStatsOptionsPolicy,
)
from app.ScriptingFiles.FullDataScript.source_ingestion.policy import (
    find_stat_violation,
    CountPolicy,
)
from app.ScriptingFiles.FullDataScript.source_ingestion.schemas import (
    GoalieStatRow,
    SkaterStatRow,
    StatsPage,
    Standings,
    Roster,
    validate_payload,
)
from app.ScriptingFiles.FullDataScript.source_ingestion.util import (
    normalize_nationality,
    parse_number,
    order_team_abbreviations,
    normalize_position,
    hash_source_row,
)


type SourceClientFactory = Callable[[], AbstractContextManager[SourceClient]]


@runtime_checkable
class NhlStatsRepository(Protocol):
    def persist(self, snapshot: NhlStatsSnapshot) -> NhlStatsSummary: ...


@runtime_checkable
class NhlRosterRepository(Protocol):
    def persist(self, snapshot: NhlRosterSnapshot) -> RosterSummary: ...


@dataclass(slots=True, kw_only=True, frozen=True)
class NhlStatsService:
    client_factory: SourceClientFactory
    repository: NhlStatsRepository
    options: NhlStatsOptions
    context: IngestionContext | None = None

    def ingest(self) -> NhlStatsSummary:
        if violation := NhlStatsOptionsPolicy(options=self.options).find_violation():
            raise violation
        jobs = (
            StatsJob(kind=kind, season=season, game_type=game_type)
            for kind, season, game_type in product(
                PlayerKind,
                range(self.options.first_season, self.options.last_season + 1),
                (2, 3),
            )
        )
        rows: list[StatRow] = []
        with ThreadPoolExecutor(max_workers=self.options.workers) as executor:
            futures = {executor.submit(self.fetch_job, job): job for job in jobs}
            for future in as_completed(futures):
                rows.extend(future.result())
        report_ingestion_progress(
            self.context, event="ingestion.validated", values={"validated": len(rows)}
        )
        return self.repository.persist(NhlStatsSnapshot(rows=tuple(rows)))

    def fetch_job(self, job: StatsJob) -> tuple[StatRow, ...]:
        context = (
            replace(self.context, stage="nhl_stats_fetch")
            if self.context is not None
            else None
        )
        report_ingestion_progress(
            context,
            event="ingestion.worker_started",
            values={
                "season": job.season,
                "game_type": job.game_type,
                "player_kind": job.kind.value,
            },
            level=LogLevel.DEBUG,
        )
        with self.client_factory() as client:
            raw = fetch_stats_pages(
                client, job, self.options.page_size, self.options.maximum_pages
            )
        if len(raw) == 0:
            raise PayloadViolation(
                source=f"NHL {job.kind} stats",
                reason=f"are incomplete for {job.season}/{job.game_type}",
            )
        layout = select_stat_layout(job.kind, advanced=False)
        consistent = tuple(
            row for row in raw if not skip_inconsistent_row(row, job, context)
        )
        skipped = len(raw) - len(consistent)
        if skipped == len(raw) or skipped > max(1, len(raw) // 100):
            raise PayloadViolation(
                source=f"NHL {job.kind} {job.season}/{job.game_type}",
                reason=f"has {skipped} of {len(raw)} rows whose totals disagree",
            )
        rows = tuple(normalize_stat_row(row, job, layout) for row in consistent)
        report_ingestion_progress(
            context,
            event="ingestion.worker_finished",
            values={
                "season": job.season,
                "game_type": job.game_type,
                "player_kind": job.kind.value,
                "fetched": len(raw),
                "validated": len(rows),
            },
            level=LogLevel.DEBUG,
        )
        return rows


def skip_inconsistent_row(
    row: dict[str, object], job: StatsJob, context: IngestionContext | None
) -> bool:
    """The NHL API occasionally publishes a row whose own totals disagree."""
    source = f"NHL {job.kind} {job.season}/{job.game_type}"
    if find_stat_violation(job.kind, row, source=source) is None:
        return False
    report_ingestion_progress(
        context,
        event="ingestion.row_skipped",
        values={
            "season": job.season,
            "game_type": job.game_type,
            "player_kind": job.kind.value,
            "player_id": str(row.get("playerId")),
        },
        level=LogLevel.WARNING,
    )
    return True


def stats_page_params(
    job: StatsJob, start: int, page_size: int
) -> dict[str, str | int]:
    """Query for one page of the NHL stats API's per-season summary.

    Since late 2026 the API answers 400 "Unsupported request" unless the query
    has a sort and names the season as a range in this exact order:
    `gameTypeId=G and seasonId<=S and seasonId>=S`. Sorting by player ID also
    keeps the pages stable.
    """
    season = f"{job.season}{job.season + 1}"
    return {
        "isAggregate": "false",
        "isGame": "false",
        "sort": '[{"property":"playerId","direction":"ASC"}]',
        "start": start,
        "limit": page_size,
        "cayenneExp": (
            f"gameTypeId={job.game_type} and seasonId<={season} and seasonId>={season}"
        ),
    }


def fetch_stats_pages(
    client: SourceClient, job: StatsJob, page_size: int = 100, maximum_pages: int = 1000
) -> tuple[dict[str, object], ...]:
    source = f"NHL {job.kind} {job.season}/{job.game_type}"
    rows: list[dict[str, object]] = []
    start = 0
    more = True
    expected_total: int | None = None
    page_count = 0
    while more and page_count < maximum_pages:
        page_count += 1
        raw = client.get_json(
            f"https://api.nhle.com/stats/rest/en/{job.kind}/summary",
            params=stats_page_params(job, start, page_size),
        )
        if not isinstance(raw, dict) or not isinstance(raw.get("data"), list):
            raise PayloadViolation(source=source, reason="data must be a list")
        page = validate_payload(raw, StatsPage, source=source)
        page_rows = page.data
        if page.total is not None:
            if expected_total is not None and page.total != expected_total:
                raise PaginationViolation(
                    source=source, start=start, reason="total changed between pages"
                )
            expected_total = page.total
        if len(page_rows) > page_size:
            raise PaginationViolation(
                source=source, start=start, reason="page exceeds requested limit"
            )
        invalid = next(
            (
                index
                for index, row in enumerate(page_rows)
                if row.get("playerId") in (None, "")
            ),
            None,
        )
        if invalid is not None:
            raise PayloadViolation(
                source=source, reason=f"row {invalid} is missing playerId"
            )
        if (
            len(page_rows) == 0
            and expected_total is not None
            and start < expected_total
        ):
            raise PaginationViolation(
                source=source, start=start, reason="empty page before total was reached"
            )
        rows.extend(page_rows)
        start += len(page_rows)
        if expected_total is not None and start > expected_total:
            raise PaginationViolation(
                source=source, start=start, reason="received more rows than total"
            )
        more = len(page_rows) > 0 and (
            start < expected_total
            if expected_total is not None
            else len(page_rows) == page_size
        )
    if more:
        raise PaginationViolation(
            source=source, start=start, reason="page limit exceeded"
        )
    return tuple(rows)


def normalize_stat_row(
    raw: dict[str, object], job: StatsJob, layout: StatLayout
) -> StatRow:
    source = f"NHL {job.kind} {job.season}/{job.game_type}"
    value = validate_payload(
        raw,
        SkaterStatRow if job.kind == PlayerKind.SKATER else GoalieStatRow,
        source=source,
    )
    if violation := find_stat_violation(job.kind, raw, source=source):
        raise violation
    return StatRow(
        kind=job.kind,
        external_id=str(value.playerId),
        season=job.season,
        name=next(
            (
                name
                for name in (value.skaterFullName, value.goalieFullName, value.lastName)
                if name is not None and name != ""
            ),
            "Unknown",
        ),
        position=normalize_position(value.positionCode, job.kind == PlayerKind.GOALIE),
        shoots_catches=value.shootsCatches,
        teams=order_team_abbreviations(value.teamAbbrevs),
        game_type=job.game_type,
        situation=None,
        metrics=tuple(
            parse_number(raw.get(spec.source_field), spec.integer)
            for spec in layout.metrics
        ),
        source_row_hash=hash_source_row(raw),
    )


@dataclass(slots=True, kw_only=True, frozen=True)
class NhlRosterService:
    client: SourceClient
    repository: NhlRosterRepository
    options: NhlRosterOptions
    context: IngestionContext | None = None

    def ingest(self) -> RosterSummary:
        standings = validate_payload(
            self.client.get_json("https://api-web.nhle.com/v1/standings/now"),
            Standings,
            source="NHL rosters",
        )
        teams = tuple(
            Team(
                abbreviation=str(row.teamAbbrev),
                name=row.teamName,
                city=row.placeName,
            )
            for row in standings.standings
        )
        unique = {team.abbreviation: team for team in teams}
        if violation := CountPolicy(
            source="NHL rosters teams", minimum=self.options.minimum_teams
        ).find_violation(len(unique)):
            raise violation
        players: list[RosterPlayer] = []
        for abbreviation in unique:
            roster = validate_payload(
                self.client.get_json(
                    f"https://api-web.nhle.com/v1/roster/{abbreviation}/current"
                ),
                Roster,
                source=f"NHL roster {abbreviation}",
            )
            groups = (
                (False, roster.forwards),
                (False, roster.defensemen),
                (True, roster.goalies),
            )
            players.extend(
                RosterPlayer(
                    team=abbreviation,
                    birth_country=row.birthCountry,
                    player=Player(
                        external_id=str(row.id),
                        name=extract_roster_player_name(row.firstName, row.lastName),
                        birth_date=row.birthDate.isoformat()
                        if row.birthDate is not None
                        else None,
                        position=normalize_position(row.positionCode, goalie),
                        shoots_catches=row.shootsCatches,
                        nationality=normalize_nationality(row.birthCountry),
                    ),
                )
                for goalie, group in groups
                for row in group
            )
        if violation := CountPolicy(
            source="NHL rosters players", minimum=self.options.minimum_active_players
        ).find_violation(len(players)):
            raise violation
        report_ingestion_progress(
            self.context,
            event="ingestion.validated",
            values={"validated": len(players)},
        )
        return self.repository.persist(
            NhlRosterSnapshot(
                season=self.options.season,
                teams=tuple(unique.values()),
                players=tuple(players),
            )
        )


def extract_roster_player_name(first_name: str | None, last_name: str | None) -> str:
    first = "" if first_name is None else first_name
    last = "" if last_name is None else last_name
    return f"{first} {last}".strip()
