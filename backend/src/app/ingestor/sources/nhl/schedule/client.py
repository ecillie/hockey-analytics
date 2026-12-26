"""Schedule pagination and regular-season validation before writes."""

from dataclasses import dataclass
from datetime import date
from typing import Protocol, runtime_checkable
from app.ingestor.pipeline.tracking.domain import IngestionContext
from app.ingestor.pipeline.tracking.services import (
    report_ingestion_progress,
)
from app.util.observability.domain import LogLevel

from app.ingestor.pipeline.domain import (
    Game,
    ScheduleSummary,
)
from app.ingestor.pipeline.policy import CountPolicy
from app.ingestor.pipeline.errors import (
    PaginationViolation,
)
from app.ingestor.pipeline.repository.http import (
    SourceClient,
)
from app.ingestor.pipeline.schemas import (
    SchedulePage,
    validate_payload,
)
from app.ingestor.sources.nhl.schedule.parse import parse_schedule_page
from app.ingestor.sources.nhl.schedule.rules import (
    ScheduleOptions,
    ScheduleSnapshot,
)


@runtime_checkable
class ScheduleRepository(Protocol):
    def persist(self, snapshot: ScheduleSnapshot) -> ScheduleSummary: ...


@dataclass(slots=True, kw_only=True, frozen=True)
class ScheduleService:
    client: SourceClient
    repository: ScheduleRepository
    options: ScheduleOptions
    context: IngestionContext | None = None

    def ingest(self) -> ScheduleSummary:
        cursor_date: date | None = date(self.options.season, 10, 1)
        games: dict[int, Game] = {}
        records_read = 0
        while cursor_date is not None:
            source = f"NHL schedule {self.options.season}"
            page = validate_payload(
                self.client.get_json(
                    f"https://api-web.nhle.com/v1/schedule/{cursor_date.isoformat()}"
                ),
                SchedulePage,
                source=source,
            )
            normalized = parse_schedule_page(page, source=source)
            report_ingestion_progress(
                self.context,
                event="ingestion.page_read",
                values={"season": self.options.season, "fetched": len(normalized)},
                level=LogLevel.DEBUG,
            )
            records_read += len(normalized)
            games.update((game.external_id, game) for game in normalized)
            next_date = page.nextStartDate
            if next_date is not None and next_date <= cursor_date:
                raise PaginationViolation(
                    source=source,
                    start=records_read,
                    reason="nextStartDate must advance",
                )
            cursor_date = (
                next_date
                if next_date is not None and next_date.year <= self.options.season + 1
                else None
            )
        if violation := CountPolicy(
            source=f"NHL schedule {self.options.season} games",
            minimum=self.options.minimum_games,
        ).find_violation(len(games)):
            raise violation
        report_ingestion_progress(
            self.context,
            event="ingestion.validated",
            values={"validated": len(games), "season": self.options.season},
        )
        return self.repository.persist(
            ScheduleSnapshot(
                season=self.options.season,
                games=tuple(games.values()),
                records_read=records_read,
            )
        )
