"""Load and validate MoneyPuck snapshots before the repository is called."""

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable
from app.ingestor.pipeline.tracking.domain import IngestionContext
from app.ingestor.pipeline.tracking.services import (
    report_ingestion_progress,
)
from app.util.observability.domain import LogLevel

from app.ingestor.pipeline.errors import OptionsViolation, SkippedRatioViolation
from app.ingestor.pipeline.domain import (
    DataQualityReport,
    MoneyPuckSummary,
    PlayerKind,
    StatRow,
)
from app.ingestor.pipeline.repository.http import (
    SourceClient,
)
from app.ingestor.pipeline.domain import select_stat_layout
from app.ingestor.sources.moneypuck.parse import normalize_row
from app.ingestor.sources.moneypuck.rules import (
    HISTORICAL_LAST_SEASON,
    MoneyPuckOptions,
    MoneyPuckSnapshot,
    build_report_source,
)
from app.ingestor.pipeline.policy import (
    CsvFile,
    find_coverage_violation,
    find_quality_violation,
    RowPolicy,
    validate_model_rows,
    find_quality_options_violation,
)
from app.ingestor.pipeline.schemas import MoneyPuckRow
from app.ingestor.pipeline.util import (
    parse_csv,
)


LOGGED_SKIPS_PER_FILE = 20


@runtime_checkable
class MoneyPuckRepository(Protocol):
    def persist(self, snapshot: MoneyPuckSnapshot) -> MoneyPuckSummary: ...


def read_historical_file(path: Path, *, source: str) -> CsvFile:
    with path.open(newline="", encoding="utf-8-sig") as handle:
        text = handle.read()
    return CsvFile(
        source=source, text=text, rows=tuple(parse_csv(text, source=str(path)))
    )


@dataclass(slots=True, kw_only=True, frozen=True)
class MoneyPuckService:
    client: SourceClient
    repository: MoneyPuckRepository
    options: MoneyPuckOptions
    context: IngestionContext | None = None

    def ingest(self) -> MoneyPuckSummary:
        if violation := find_quality_options_violation(
            self.options.minimum_rows_per_kind, self.options.maximum_duplicate_ratio
        ):
            raise violation
        if not 0 <= self.options.maximum_skipped_ratio <= 1:
            raise OptionsViolation(
                reason="skipped ratio must be finite between zero and one"
            )
        rows: list[StatRow] = []
        reports = []
        for kind in PlayerKind:
            source = build_report_source(kind)
            historical = read_historical_file(
                self.options.historical_file(kind), source=f"{source} historical"
            )
            files = {"historical": historical} | self.fetch_current_files(kind)
            policy = RowPolicy(
                source=source,
                required_fields=(
                    "playerId",
                    "season",
                    "name",
                    "situation",
                    "games_played",
                    "icetime",
                ),
                grain_fields=("playerId", "season", "team", "situation"),
                expected_seasons=self.options.required_seasons(),
                integer_fields=frozenset({"playerId", "season", "games_played"}),
            )
            valid, report = validate_model_rows(
                tuple(files.values()), policy, MoneyPuckRow
            )
            for origin, file in files.items():
                self.report_skips(report, file, kind=kind, origin=origin)
            report_ingestion_progress(
                self.context,
                event="ingestion.rows_read",
                values={
                    "fetched": report.records_read,
                    "validated": len(valid),
                    "player_kind": kind.value,
                },
                level=LogLevel.DEBUG,
            )
            for file in files.values():
                self.check_skipped_ratio(report, file)
            if violation := find_coverage_violation(report.seasons, policy):
                raise violation
            if violation := find_quality_violation(
                report,
                minimum_rows=self.options.minimum_rows_per_kind,
                maximum_duplicate_ratio=self.options.maximum_duplicate_ratio,
            ):
                raise violation
            layout = select_stat_layout(kind, advanced=True)
            rows.extend(normalize_row(row, kind, layout) for row in valid)
            reports.append(report)
        report_ingestion_progress(
            self.context, event="ingestion.validated", values={"validated": len(rows)}
        )
        return self.repository.persist(
            MoneyPuckSnapshot(rows=tuple(rows), quality=tuple(reports))
        )

    def fetch_current_files(self, kind: PlayerKind) -> dict[str, CsvFile]:
        """Fetch one live file per season, oldest first, keyed by its origin.

        The newest is "current"; each earlier one is named by its season.
        """
        source = build_report_source(kind)
        urls = self.options.current_urls(kind)
        files = {}
        for season, url in enumerate(urls, start=HISTORICAL_LAST_SEASON + 1):
            origin = "current" if url == urls[-1] else str(season)
            text = self.client.get_csv(url)
            files[origin] = CsvFile(
                source=f"{source} {origin}",
                text=text,
                rows=tuple(parse_csv(text, source=f"{source} {origin}")),
            )
        return files

    def report_skips(
        self,
        report: DataQualityReport,
        file: CsvFile,
        *,
        kind: PlayerKind,
        origin: str,
    ) -> None:
        skips = [skip for skip in report.skipped if skip.source == file.source]
        values = {"file": f"{kind.value}.{origin}", "player_kind": kind.value}
        for skip in skips[:LOGGED_SKIPS_PER_FILE]:
            report_ingestion_progress(
                self.context,
                event="ingestion.row_skipped",
                values=values | {"fields": ".".join(skip.fields), "line": skip.line},
                level=LogLevel.WARNING,
            )
        if len(skips) > LOGGED_SKIPS_PER_FILE:
            report_ingestion_progress(
                self.context,
                event="ingestion.rows_skipped",
                values=values | {"rows": len(skips)},
                level=LogLevel.WARNING,
            )

    def check_skipped_ratio(self, report: DataQualityReport, file: CsvFile) -> None:
        skipped = sum(skip.source == file.source for skip in report.skipped)
        ratio = skipped / len(file.rows) if len(file.rows) > 0 else 0.0
        if ratio > self.options.maximum_skipped_ratio:
            raise SkippedRatioViolation(
                source=file.source,
                actual=ratio,
                maximum=self.options.maximum_skipped_ratio,
            )
