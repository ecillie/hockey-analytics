"""Bounded NHL stats fetching, landing and validation before writes."""

import json
import logging
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import AbstractContextManager
from dataclasses import dataclass
from itertools import product
from typing import Protocol, runtime_checkable
from dataclasses import replace
from app.ingestor.pipeline.tracking.domain import IngestionContext
from app.ingestor.pipeline.tracking.services import (
    report_ingestion_progress,
)
from app.util.observability.domain import LogLevel

from app.ingestor.pipeline.domain import (
    NhlStatsSummary,
    PlayerKind,
    StatRow,
    WriteCounts,
)
from app.ingestor.pipeline.errors import (
    PaginationViolation,
    PayloadViolation,
)
from app.ingestor.pipeline.landing import RawPayload, land_source
from app.ingestor.pipeline.repository.http import SourceClient
from app.ingestor.pipeline.domain import select_stat_layout
from app.ingestor.sources.nhl.stats.parse import (
    normalize_stat_row,
)
from app.ingestor.sources.nhl.stats.rules import (
    NhlStatsOptions,
    NhlStatsOptionsPolicy,
    NhlStatsSnapshot,
    StatsJob,
    skip_inconsistent_row,
)
from app.ingestor.pipeline.schemas import (
    StatsPage,
    validate_payload,
)


logger = logging.getLogger(__name__)

type SourceClientFactory = Callable[[], AbstractContextManager[SourceClient]]


@runtime_checkable
class NhlStatsRepository(Protocol):
    def persist(self, snapshot: NhlStatsSnapshot) -> NhlStatsSummary: ...


@dataclass(slots=True, kw_only=True, frozen=True)
class NhlStatsService:
    client_factory: SourceClientFactory
    repository: NhlStatsRepository
    options: NhlStatsOptions
    context: IngestionContext | None = None
    land: Callable[[str, Sequence[RawPayload]], bool] = land_source

    def ingest(self) -> NhlStatsSummary:
        if violation := NhlStatsOptionsPolicy(options=self.options).find_violation():
            raise violation
        jobs = tuple(
            StatsJob(kind=kind, season=season, game_type=game_type)
            for kind, season, game_type in product(
                PlayerKind,
                range(self.options.first_season, self.options.last_season + 1),
                (2, 3),
            )
        )
        received: dict[StatsJob, list[RawPayload]] = {job: [] for job in jobs}
        fetched: dict[StatsJob, tuple[dict[str, object], ...]] = {}
        failures: list[Exception] = []
        with ThreadPoolExecutor(max_workers=self.options.workers) as executor:
            futures = {
                executor.submit(self.fetch_job, job, received[job]): job for job in jobs
            }
            for future in as_completed(futures):
                try:
                    fetched[futures[future]] = future.result()
                except Exception as error:
                    failures.append(error)
        # Landed on this thread, which carries the run, and before a failed job
        # is raised, so that a refused response is in storage too.
        payloads = tuple(payload for job in jobs for payload in received[job])
        try:
            unchanged = self.land("nhl", payloads)
        except Exception as error:
            # This error replaces the fetch error, so it has to name it. The
            # structured log leaves notes out, so the fetch error is logged too.
            if len(failures) > 0:
                error.add_note(
                    f"An NHL stats fetch had already failed: {failures[0]!r}"
                )
                context_fields = {} if self.context is None else self.context.fields
                logger.warning(
                    "NHL stats fetch failed",
                    exc_info=failures[0],
                    extra=context_fields | {"event": "ingestion.fetch_failed"},
                )
            raise
        if len(failures) > 0:
            raise failures[0]
        if unchanged:
            return NhlStatsSummary(
                skater=0,
                goalie=0,
                team_stints=0,
                counts=WriteCounts(
                    records_read=0,
                    records_created=0,
                    records_updated=0,
                    records_skipped=len(payloads),
                ),
            )
        rows = tuple(row for job in jobs for row in self.parse_job(job, fetched[job]))
        report_ingestion_progress(
            self.context, event="ingestion.validated", values={"validated": len(rows)}
        )
        return self.repository.persist(NhlStatsSnapshot(rows=rows))

    def build_job_context(self) -> IngestionContext | None:
        if self.context is None:
            return None
        return replace(self.context, stage="nhl_stats_fetch")

    def fetch_job(
        self, job: StatsJob, received: list[RawPayload]
    ) -> tuple[dict[str, object], ...]:
        report_ingestion_progress(
            self.build_job_context(),
            event="ingestion.worker_started",
            values={
                "season": job.season,
                "game_type": job.game_type,
                "player_kind": job.kind.value,
            },
            level=LogLevel.DEBUG,
        )
        with self.client_factory() as client:
            return fetch_stats_pages(
                client,
                job,
                self.options.page_size,
                self.options.maximum_pages,
                received=received,
            )

    def parse_job(
        self, job: StatsJob, raw: tuple[dict[str, object], ...]
    ) -> tuple[StatRow, ...]:
        context = self.build_job_context()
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


def build_page_payload(job: StatsJob, start: int, content: bytes) -> RawPayload:
    # Landed and hashed as received, with no normalising: two fetches of one
    # finished season return byte-identical bodies. The key carries what decides
    # where the rows are persisted: kind, report, season, game type and page.
    return RawPayload(
        external_key=f"{job.kind.value}/summary/{job.season}/{job.game_type}/{start}",
        content=content,
        content_type="application/json",
    )


def decode_page(content: bytes, *, source: str) -> object:
    try:
        return json.loads(content)
    except ValueError as error:
        raise PayloadViolation(source=source, reason="response is not JSON") from error


def fetch_stats_pages(
    client: SourceClient,
    job: StatsJob,
    page_size: int = 100,
    maximum_pages: int = 1000,
    *,
    received: list[RawPayload],
) -> tuple[dict[str, object], ...]:
    """Page through one job, adding each body to `received` before reading it."""
    source = f"NHL {job.kind} {job.season}/{job.game_type}"
    rows: list[dict[str, object]] = []
    start = 0
    more = True
    expected_total: int | None = None
    page_count = 0
    while more and page_count < maximum_pages:
        page_count += 1
        content = client.get_json_bytes(
            f"https://api.nhle.com/stats/rest/en/{job.kind}/summary",
            params=stats_page_params(job, start, page_size),
        )
        received.append(build_page_payload(job, start, content))
        raw = decode_page(content, source=source)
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
