"""NHL stats options, snapshots and row-skipping rules."""

from dataclasses import dataclass
from app.ingestor.pipeline.tracking.domain import IngestionContext
from app.ingestor.pipeline.tracking.services import (
    report_ingestion_progress,
)
from app.util.observability.domain import LogLevel

from app.ingestor.pipeline.domain import (
    PlayerKind,
    StatRow,
)
from app.ingestor.pipeline.errors import (
    OptionsViolation,
)
from app.ingestor.pipeline.policy import (
    find_stat_violation,
)


@dataclass(slots=True, kw_only=True, frozen=True)
class NhlStatsOptions:
    first_season: int = 2008
    last_season: int = 2025
    workers: int = 6
    page_size: int = 100
    maximum_pages: int = 1000


@dataclass(slots=True, kw_only=True, frozen=True)
class StatsJob:
    kind: PlayerKind
    season: int
    game_type: int


@dataclass(slots=True, kw_only=True, frozen=True)
class NhlStatsSnapshot:
    rows: tuple[StatRow, ...]


@dataclass(slots=True, kw_only=True, frozen=True)
class NhlStatsOptionsPolicy:
    options: NhlStatsOptions

    def find_violation(self) -> OptionsViolation | None:
        if (
            self.options.first_season > self.options.last_season
            or self.options.workers < 1
            or self.options.page_size < 1
            or self.options.maximum_pages < 1
        ):
            return OptionsViolation(
                reason="NHL season range, workers, and page size must be valid"
            )
        return None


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
