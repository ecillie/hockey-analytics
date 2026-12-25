"""Load and validate MoneyPuck snapshots before the repository is called."""

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable
from app.ingestor.pipeline.tracking.domain import IngestionContext
from app.ingestor.pipeline.tracking.services import (
    report_ingestion_progress,
)
from app.util.observability.domain import LogLevel

from app.ingestor.pipeline.domain import (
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
    MoneyPuckOptions,
    MoneyPuckSnapshot,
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
        rows: list[StatRow] = []
        reports = []
        for kind in PlayerKind:
            source = f"MoneyPuck {kind}"
            historical = read_historical_file(
                self.options.historical_file(kind), source=f"{source} historical"
            )
            current_text = self.client.get_csv(self.options.current_url(kind))
            current = CsvFile(
                source=f"{source} current",
                text=current_text,
                rows=tuple(parse_csv(current_text, source=source)),
            )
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
                expected_seasons=self.options.expected_seasons,
                integer_fields=frozenset({"playerId", "season", "games_played"}),
            )
            valid, report = validate_model_rows(
                (historical, current), policy, MoneyPuckRow
            )
            for skip in report.skipped:
                origin = "historical" if skip.source == historical.source else "current"
                report_ingestion_progress(
                    self.context,
                    event="ingestion.row_skipped",
                    values={
                        "file": f"{kind.value}.{origin}",
                        "fields": ".".join(skip.fields),
                        "line": skip.line,
                        "player_kind": kind.value,
                    },
                    level=LogLevel.WARNING,
                )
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
