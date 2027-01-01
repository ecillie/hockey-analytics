"""Load and validate MoneyPuck snapshots before the repository is called."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol, runtime_checkable
from app.ingestor.pipeline.tracking.domain import IngestionContext
from app.ingestor.pipeline.tracking.services import (
    report_ingestion_progress,
)
from app.util.observability.domain import LogLevel

from app.ingestor.pipeline.errors import (
    OptionsViolation,
    PayloadViolation,
    SkippedRatioViolation,
)
from app.ingestor.pipeline.domain import (
    DataQualityReport,
    MoneyPuckSummary,
    PlayerKind,
    StatRow,
    WriteCounts,
)
from app.ingestor.pipeline.landing import RawPayload, land_source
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


@dataclass(slots=True, kw_only=True, frozen=True)
class MoneyPuckFile:
    """One file as landed, with the label its rows are reported under."""

    source: str
    payload: RawPayload

    def parse(self) -> CsvFile:
        try:
            text = self.payload.content.decode("utf-8-sig")
        except UnicodeDecodeError as error:
            raise PayloadViolation(source=self.source, reason="not UTF-8") from error
        return CsvFile(
            source=self.source,
            text=text,
            rows=tuple(parse_csv(text, source=self.source)),
        )


def build_file(
    kind: PlayerKind, *, origin: str, key: str, content: bytes
) -> MoneyPuckFile:
    # The bytes are landed and hashed as fetched or read, with no normalising:
    # MoneyPuck serves static files, so unchanged data is byte for byte the same.
    return MoneyPuckFile(
        source=f"{build_report_source(kind)} {origin}",
        payload=RawPayload(
            external_key=f"{kind.value}/{key}",
            content=content,
            content_type="text/csv",
        ),
    )


@dataclass(slots=True, kw_only=True, frozen=True)
class MoneyPuckService:
    client: SourceClient
    repository: MoneyPuckRepository
    options: MoneyPuckOptions
    context: IngestionContext | None = None
    land: Callable[[str, Sequence[RawPayload]], bool] = land_source

    def ingest(self) -> MoneyPuckSummary:
        if violation := find_quality_options_violation(
            self.options.minimum_rows_per_kind, self.options.maximum_duplicate_ratio
        ):
            raise violation
        if not 0 <= self.options.maximum_skipped_ratio <= 1:
            raise OptionsViolation(
                reason="skipped ratio must be finite between zero and one"
            )
        read = {kind: self.read_files(kind) for kind in PlayerKind}
        payloads = tuple(
            file.payload for files in read.values() for file in files.values()
        )
        if self.land("moneypuck", payloads):
            return MoneyPuckSummary(
                players=0,
                skater=0,
                goalie=0,
                counts=WriteCounts(
                    records_read=0,
                    records_created=0,
                    records_updated=0,
                    records_skipped=len(payloads),
                ),
            )
        rows: list[StatRow] = []
        reports = []
        for kind in PlayerKind:
            source = build_report_source(kind)
            files = {origin: file.parse() for origin, file in read[kind].items()}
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

    def read_files(self, kind: PlayerKind) -> dict[str, MoneyPuckFile]:
        """Read the historical file, then one live file per later season.

        The newest is "current"; each earlier one is named by its season. A
        file's external key carries the season, not "current", so that the same
        bytes standing for another season are not taken as unchanged.
        """
        historical = self.options.historical_file(kind).read_bytes()
        files = {
            "historical": build_file(
                kind, origin="historical", key="historical", content=historical
            )
        }
        urls = self.options.current_urls(kind)
        for season, url in enumerate(urls, start=HISTORICAL_LAST_SEASON + 1):
            origin = "current" if url == urls[-1] else str(season)
            files[origin] = build_file(
                kind,
                origin=origin,
                key=str(season),
                content=self.client.get_bytes(url),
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
