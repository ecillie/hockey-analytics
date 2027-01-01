"""MoneyPuck fetch options and immutable validated snapshots."""

from dataclasses import dataclass
from pathlib import Path
from app.ingestor.pipeline.domain import (
    DataQualityReport,
    PlayerKind,
    StatRow,
)


HISTORICAL_FIRST_SEASON: int = 2008
HISTORICAL_LAST_SEASON: int = 2024
LIVE_URL = (
    "https://moneypuck.com/moneypuck/playerData/seasonSummary/"
    "{season}/regular/{kind}s.csv"
)


@dataclass(slots=True, kw_only=True, frozen=True)
class MoneyPuckOptions:
    skater_file: Path
    goalie_file: Path
    latest_season: int = HISTORICAL_LAST_SEASON + 1
    # None requires every season up to latest_season; an empty tuple requires none.
    expected_seasons: tuple[int, ...] | None = None
    minimum_rows_per_kind: int = 100
    maximum_duplicate_ratio: float = 0.01
    maximum_skipped_ratio: float = 0.01

    def historical_file(self, kind: PlayerKind) -> Path:
        return self.skater_file if kind == PlayerKind.SKATER else self.goalie_file

    def required_seasons(self) -> tuple[int, ...]:
        if self.expected_seasons is None:
            return tuple(range(HISTORICAL_FIRST_SEASON, self.latest_season + 1))
        return self.expected_seasons

    def current_urls(self, kind: PlayerKind) -> tuple[str, ...]:
        """Return one live URL per season after the historical files, oldest first."""
        return tuple(
            LIVE_URL.format(season=season, kind=kind.value)
            for season in range(HISTORICAL_LAST_SEASON + 1, self.latest_season + 1)
        )


@dataclass(slots=True, kw_only=True, frozen=True)
class MoneyPuckSnapshot:
    rows: tuple[StatRow, ...]
    quality: tuple[DataQualityReport, ...]


def build_report_source(kind: PlayerKind) -> str:
    """Return the label of one kind's quality report and of its skipped rows."""
    return f"MoneyPuck {kind}"
