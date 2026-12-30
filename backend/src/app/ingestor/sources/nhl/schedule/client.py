"""Schedule pagination and regular-season validation before writes."""

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Protocol, runtime_checkable
from app.ingestor.pipeline.landing import RawPayload, land_source
from app.ingestor.pipeline.tracking.domain import IngestionContext
from app.ingestor.pipeline.tracking.services import (
    report_ingestion_progress,
)
from app.util.observability.domain import LogLevel

from app.ingestor.pipeline.domain import (
    Game,
    ScheduleSummary,
    WriteCounts,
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
from app.ingestor.pipeline.util import decode_page
from app.ingestor.sources.nhl.schedule.parse import parse_schedule_page
from app.ingestor.sources.nhl.schedule.rules import (
    ScheduleOptions,
    ScheduleSnapshot,
)

logger = logging.getLogger(__name__)


@runtime_checkable
class ScheduleRepository(Protocol):
    def persist(self, snapshot: ScheduleSnapshot) -> ScheduleSummary: ...


@dataclass(slots=True, kw_only=True, frozen=True)
class ScheduleService:
    client: SourceClient
    repository: ScheduleRepository
    options: ScheduleOptions
    context: IngestionContext | None = None
    land: Callable[[str, Sequence[RawPayload]], bool] = land_source

    def ingest(self) -> ScheduleSummary:
        received: list[RawPayload] = []
        try:
            games, records_read = self.fetch_games(received)
        except Exception as failure:
            if len(received) > 0:
                try:
                    self.land("nhl", tuple(received))
                except Exception:
                    # The storage error replaces the first error, and the Azure
                    # SDK raises from None, which hides it, so it is logged here.
                    context_fields = {} if self.context is None else self.context.fields
                    logger.warning(
                        "NHL schedule fetch failed",
                        exc_info=failure,
                        extra=context_fields | {"event": "ingestion.fetch_failed"},
                    )
                    raise
            raise
        if self.land("nhl", tuple(received)):
            return ScheduleSummary(
                games=0,
                counts=WriteCounts(
                    records_read=0,
                    records_created=0,
                    records_updated=0,
                    records_skipped=len(received),
                ),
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
                games=tuple(games),
                records_read=records_read,
            )
        )

    def fetch_games(self, received: list[RawPayload]) -> tuple[list[Game], int]:
        """Page through the season, adding each body to `received` before reading it.

        Returns the games, the last copy of each, and how many rows held them.
        """
        source = f"NHL schedule {self.options.season}"
        cursor_date: date | None = date(self.options.season, 10, 1)
        games: dict[int, Game] = {}
        records_read = 0
        while cursor_date is not None:
            content = self.client.get_json_bytes(
                f"https://api-web.nhle.com/v1/schedule/{cursor_date.isoformat()}"
            )
            received.append(self.build_payload(cursor_date, content))
            page = validate_payload(
                decode_page(content, source=source), SchedulePage, source=source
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
        return list(games.values()), records_read

    def build_payload(self, page_date: date, content: bytes) -> RawPayload:
        # Landed and hashed as received, with nothing normalised: two fetches of
        # one unchanged page returned byte-identical bodies. The season is in the
        # key because it decides where paging stops and what is saved.
        return RawPayload(
            external_key=f"schedule/{page_date.isoformat()}/{self.options.season}",
            content=content,
            content_type="application/json",
        )
