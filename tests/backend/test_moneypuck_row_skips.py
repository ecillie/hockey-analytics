"""A bad MoneyPuck row is skipped and reported, and the rest of the file is written."""

from dataclasses import dataclass
import json
import logging
from pathlib import Path

import pytest
from sqlalchemy import text

from app.ingestor import ingestion
from app.ingestor.pipeline.domain import PlayerKind
from app.ingestor.pipeline.errors import (
    ColumnViolation,
    DuplicateRatioViolation,
    PayloadViolation,
    RowCountViolation,
    SeasonCoverageViolation,
    SkippedRatioViolation,
)
from app.ingestor.pipeline.tests.fakes import MemorySourceClient
from app.ingestor.pipeline.tests.responses import CsvResponse
from app.ingestor.pipeline.tracking.domain import IngestionContext
from app.ingestor.sources.moneypuck.client import MoneyPuckService
from app.ingestor.sources.moneypuck.rules import MoneyPuckOptions
from app.ingestor.sources.moneypuck.tests.fakes import (
    MemoryMoneyPuckRepository,
    land_as_new,
)
from app.util.observability.domain import InvocationContext
from app.util.observability.formatting import SafeFormatter

HEADER = "playerId,season,name,team,position,situation,games_played,icetime\n"
GOALIES = HEADER + "90,2024,Goalie,BBB,G,all,8,1000\n"
CURRENT_GOALIES = HEADER + "90,2025,Goalie,BBB,G,all,8,1000\n"
DEFAULT_SKIPPED_RATIO = MoneyPuckOptions(
    skater_file=Path(), goalie_file=Path()
).maximum_skipped_ratio


def row(player_id: str, season: int = 2024, *, games: str = "10") -> str:
    return f"{player_id},{season},Player,AAA,C,all,{games},1200\n"


@dataclass(slots=True, kw_only=True, frozen=True)
class Feed:
    historical: str
    current: str
    expected_seasons: tuple[int, ...] = ()
    minimum_rows: int = 0
    maximum_duplicate_ratio: float = 1.0
    maximum_skipped_ratio: float = 1.0


@dataclass(slots=True, kw_only=True, frozen=True)
class Run:
    service: MoneyPuckService
    repository: MemoryMoneyPuckRepository


@pytest.fixture
def build_run(tmp_path):
    def build(feed: Feed) -> Run:
        skaters = tmp_path / "skaters.csv"
        goalies = tmp_path / "goalies.csv"
        skaters.write_text(feed.historical, encoding="utf-8", newline="")
        goalies.write_text(GOALIES, encoding="utf-8", newline="")
        options = MoneyPuckOptions(
            skater_file=skaters,
            goalie_file=goalies,
            expected_seasons=feed.expected_seasons,
            minimum_rows_per_kind=feed.minimum_rows,
            maximum_duplicate_ratio=feed.maximum_duplicate_ratio,
            maximum_skipped_ratio=feed.maximum_skipped_ratio,
        )
        client = MemorySourceClient(
            csv_files={
                options.current_urls(PlayerKind.SKATER)[0]: feed.current,
                options.current_urls(PlayerKind.GOALIE)[0]: CURRENT_GOALIES,
            }
        )
        repository = MemoryMoneyPuckRepository()
        context = IngestionContext(
            invocation=InvocationContext(
                invocation_id="test", source="moneypuck", started_ns=0
            ),
            source="moneypuck",
            stage="ingest_moneypuck",
        )
        return Run(
            service=MoneyPuckService(
                client=client,
                repository=repository,
                options=options,
                context=context,
                land=land_as_new,
            ),
            repository=repository,
        )

    return build


def written_skaters(run: Run) -> list[tuple[str, int, object]]:
    return [
        (stored.external_id, stored.season, stored.metrics[0])
        for stored in run.repository.snapshots[0].rows
        if stored.kind == "skater"
    ]


def stray_quote_row(player_id: str, season: int = 2024) -> str:
    return f'{player_id},{season},"Player,AAA,C,all,10,1200\n'


class TestBadRowsInBothFiles:
    def test_the_other_rows_are_written_and_each_skip_is_logged(
        self, build_run, caplog
    ):
        # A blank line moves the bad row down the file.
        historical = (
            HEADER
            + row("1")
            + "\n"
            + '2,2024,"Comma, Quoted",AAA,C,all,10,1200\n'
            + row("3", games="987654.5")
        )
        current = HEADER + row("", 2025, games="-1") + row("4", 2025)
        run = build_run(Feed(historical=historical, current=current))

        with caplog.at_level(logging.WARNING):
            run.service.ingest()

        assert written_skaters(run) == [
            ("1", 2024, 10),
            ("2", 2024, 10),
            ("4", 2025, 10),
        ]
        rendered = [
            SafeFormatter().format(record)
            for record in caplog.records
            if record.levelno == logging.WARNING
        ]
        warnings = [json.loads(line.removeprefix("event ")) for line in rendered]
        assert [
            (warning["file"], warning["line"], warning["fields"])
            for warning in warnings
        ] == [
            ("skater.historical", 5, "games_played"),
            ("skater.current", 2, "playerId.games_played"),
        ]
        assert all("987654.5" not in line for line in rendered)
        report = run.repository.snapshots[0].quality[0]
        assert (report.records_read, report.records_valid) == (5, 3)
        assert [skip.source for skip in report.skipped] == [
            "MoneyPuck skater historical",
            "MoneyPuck skater current",
        ]
        assert "games_played: " in report.skipped[0].reason


class TestOverLongRow:
    def test_it_is_skipped_and_logged_and_the_other_rows_are_written(
        self, build_run, caplog
    ):
        over_long = row("2").removesuffix("\n") + ",987654.5\n"
        run = build_run(
            Feed(
                historical=HEADER + row("1") + over_long + row("3"),
                current=HEADER + row("4", 2025),
            )
        )

        with caplog.at_level(logging.WARNING):
            run.service.ingest()

        assert written_skaters(run) == [
            ("1", 2024, 10),
            ("3", 2024, 10),
            ("4", 2025, 10),
        ]
        (skip,) = run.repository.snapshots[0].quality[0].skipped
        assert (skip.line, skip.fields) == (3, ("row_width",))
        assert "987654.5" not in skip.reason
        (line,) = [
            SafeFormatter().format(record)
            for record in caplog.records
            if record.levelno == logging.WARNING
        ]
        warning = json.loads(line.removeprefix("event "))
        assert (warning["line"], warning["fields"]) == (3, "row_width")
        assert "987654.5" not in line

    def test_it_counts_toward_the_skipped_share(self, build_run):
        run = build_run(
            Feed(
                historical=HEADER + rows(1, 1),
                current=HEADER + row("2", 2025).removesuffix("\n") + ",extra\n",
                maximum_skipped_ratio=DEFAULT_SKIPPED_RATIO,
            )
        )
        with pytest.raises(SkippedRatioViolation):
            run.service.ingest()
        assert run.repository.snapshots == []


class TestBadLaterDuplicate:
    def test_the_earlier_good_row_is_kept(self, build_run):
        run = build_run(
            Feed(
                historical=HEADER + row("1", games="10"),
                current=HEADER + row("1", games="-1"),
            )
        )
        run.service.ingest()
        assert written_skaters(run) == [("1", 2024, 10)]
        assert run.repository.snapshots[0].quality[0].duplicate_records == 0


class TestQualityChecksCountOnlyGoodRows:
    @pytest.fixture(
        params=[
            pytest.param(
                (
                    Feed(
                        historical=HEADER + row("1"),
                        current=HEADER + row("2", games="x"),
                        minimum_rows=2,
                    ),
                    RowCountViolation,
                ),
                id="minimum-rows",
            ),
            pytest.param(
                (
                    Feed(
                        historical=HEADER + row("1"),
                        current=HEADER + row("2", 2025, games="x"),
                        expected_seasons=(2024, 2025),
                    ),
                    SeasonCoverageViolation,
                ),
                id="season-coverage",
            ),
            pytest.param(
                (
                    # One duplicate in two good rows; over all four it would pass.
                    Feed(
                        historical=HEADER + row("1") + row("1"),
                        current=HEADER + row("2", games="x") + row("3", games="x"),
                        maximum_duplicate_ratio=0.4,
                    ),
                    DuplicateRatioViolation,
                ),
                id="duplicate-ratio",
            ),
            pytest.param(
                (
                    Feed(
                        historical=HEADER + row("1", games="x"),
                        current=HEADER + row("2", games="x"),
                        minimum_rows=1,
                    ),
                    RowCountViolation,
                ),
                id="every-row-bad",
            ),
        ]
    )
    def case(self, request, build_run):
        feed, violation = request.param
        return build_run(feed), violation

    def test_the_run_fails(self, case):
        run, violation = case
        with pytest.raises(violation):
            run.service.ingest()
        assert run.repository.snapshots == []


class TestWholeFileProblems:
    @pytest.fixture(
        params=[
            pytest.param(
                (Feed(historical="", current=""), PayloadViolation), id="empty"
            ),
            pytest.param(
                (
                    Feed(historical="playerId\n1\n", current=HEADER + row("2")),
                    ColumnViolation,
                ),
                id="missing-columns-in-one-file",
            ),
            pytest.param(
                (
                    Feed(historical=HEADER + row("1"), current="name,name\na,b\n"),
                    PayloadViolation,
                ),
                id="duplicate-columns",
            ),
            pytest.param(
                (
                    Feed(
                        historical=HEADER + stray_quote_row("1") + row("2"),
                        current=HEADER + row("3", 2025),
                    ),
                    PayloadViolation,
                ),
                id="stray-quote-in-historical-file",
            ),
            pytest.param(
                (
                    Feed(
                        historical=HEADER + row("1"),
                        current=HEADER + stray_quote_row("2", 2025) + row("3", 2025),
                    ),
                    PayloadViolation,
                ),
                id="stray-quote-in-current-file",
            ),
            pytest.param(
                (
                    Feed(
                        historical=HEADER
                        + stray_quote_row("1")
                        + row("2")
                        + '3,2024,Player",AAA,C,all,10,1200\n',
                        current=HEADER + row("4", 2025),
                    ),
                    PayloadViolation,
                ),
                id="paired-stray-quotes",
            ),
            pytest.param(
                (
                    Feed(
                        historical=HEADER + row("1"),
                        current=HEADER.replace("team", '"te\nam"') + row("2", 2025),
                    ),
                    PayloadViolation,
                ),
                id="line-break-in-column-name",
            ),
            pytest.param(
                (
                    Feed(
                        historical=HEADER + row("1"),
                        current=HEADER + '2,2025,P,AAA,C,all,10,1200,"a\rb"\n',
                    ),
                    PayloadViolation,
                ),
                id="line-break-in-extra-value",
            ),
        ]
    )
    def case(self, request, build_run):
        feed, violation = request.param
        return build_run(feed), violation

    def test_the_run_fails_instead_of_skipping(self, case):
        run, violation = case
        with pytest.raises(violation):
            run.service.ingest()
        assert run.repository.snapshots == []


def rows(first_id: int, count: int, season: int = 2024, *, games: str = "10") -> str:
    return "".join(
        row(str(player_id), season, games=games)
        for player_id in range(first_id, first_id + count)
    )


class TestSkippedShareOfOneFile:
    def test_a_mostly_bad_current_file_fails_beside_a_good_historical_file(
        self, build_run
    ):
        run = build_run(
            Feed(
                historical=HEADER + rows(1, 200),
                current=HEADER + rows(201, 1, 2025) + rows(202, 50, 2025, games="x"),
                minimum_rows=100,
                maximum_skipped_ratio=DEFAULT_SKIPPED_RATIO,
            )
        )
        with pytest.raises(SkippedRatioViolation) as failure:
            run.service.ingest()
        assert failure.value.source == "MoneyPuck skater current"
        assert run.repository.snapshots == []

    def test_exactly_one_percent_skipped_succeeds(self, build_run):
        run = build_run(
            Feed(
                historical=HEADER + rows(1, 1),
                current=HEADER + rows(2, 99, 2025) + rows(101, 1, 2025, games="x"),
                maximum_skipped_ratio=DEFAULT_SKIPPED_RATIO,
            )
        )
        run.service.ingest()
        assert len(written_skaters(run)) == 100


class TestSkipWarningLimit:
    @pytest.fixture(
        params=[
            pytest.param((1.0, None), id="run-succeeds"),
            pytest.param(
                (DEFAULT_SKIPPED_RATIO, SkippedRatioViolation), id="run-fails"
            ),
        ]
    )
    def case(self, request, build_run):
        ratio, violation = request.param
        feed = Feed(
            historical=HEADER + rows(1, 1),
            current=HEADER + rows(2, 50, 2025, games="x"),
            maximum_skipped_ratio=ratio,
        )
        return build_run(feed), violation

    def test_twenty_rows_and_then_the_total_are_logged(self, case, caplog):
        run, violation = case
        with caplog.at_level(logging.WARNING):
            if violation is None:
                run.service.ingest()
            else:
                with pytest.raises(violation):
                    run.service.ingest()

        warnings = [
            json.loads(SafeFormatter().format(record).removeprefix("event "))
            for record in caplog.records
            if record.levelno == logging.WARNING
        ]
        assert [warning.get("line") for warning in warnings] == [*range(2, 22), None]
        assert (warnings[-1]["file"], warnings[-1]["rows"]) == ("skater.current", 50)


@dataclass(slots=True, kw_only=True, frozen=True)
class CurrentFileSession:
    skaters: str

    def get(self, url, timeout, params=None) -> CsvResponse:
        body = self.skaters if url.endswith("/skaters.csv") else CURRENT_GOALIES
        return CsvResponse(text=body)


class TestSkipsOnTheIngestionRun:
    @pytest.fixture
    def ingest(self, tmp_path, migrated_database):
        def ingest_files(historical: str, current: str) -> tuple:
            skaters = tmp_path / "skaters.csv"
            goalies = tmp_path / "goalies.csv"
            skaters.write_text(historical, encoding="utf-8")
            goalies.write_text(GOALIES, encoding="utf-8")
            summary = ingestion.ingest_moneypuck(
                CurrentFileSession(skaters=current),
                options=MoneyPuckOptions(
                    skater_file=skaters,
                    goalie_file=goalies,
                    expected_seasons=(),
                    minimum_rows_per_kind=0,
                    maximum_duplicate_ratio=1.0,
                    maximum_skipped_ratio=1.0,
                ),
            )
            with migrated_database.connect() as connection:
                stored = connection.execute(
                    text(
                        "SELECT status, records_skipped, metadata FROM ingestion_runs "
                        "ORDER BY id DESC LIMIT 1"
                    )
                ).one()
            return summary, stored

        return ingest_files

    @pytest.mark.integration
    def test_the_count_and_the_first_twenty_reasons_are_stored(self, ingest):
        historical = HEADER + rows(1, 1) + rows(1, 1) + rows(2, 15, games="x")
        current = HEADER + rows(20, 10, 2025, games="x") + rows(40, 1, 2025)

        summary, stored = ingest(historical, current)

        assert (stored.status, stored.records_skipped) == ("succeeded", 26)
        reasons = stored.metadata["skip_reasons"]
        assert reasons == summary["skip_reasons"]
        assert [reason.split(": ", 1)[0] for reason in reasons] == [
            *(f"MoneyPuck skater historical line {line}" for line in range(4, 19)),
            *(f"MoneyPuck skater current line {line}" for line in range(2, 7)),
        ]
        assert all("games_played: " in reason for reason in reasons)

    @pytest.mark.integration
    def test_a_run_without_skips_stores_no_reasons(self, ingest):
        summary, stored = ingest(HEADER + rows(1, 1), HEADER + rows(2, 1, 2025))

        assert (stored.status, stored.records_skipped) == ("succeeded", 0)
        assert "skip_reasons" not in summary
        assert "skip_reasons" not in stored.metadata

    @pytest.mark.integration
    def test_removed_stale_rows_are_counted_only_when_there_are_some(self, ingest):
        first, _ = ingest(HEADER + rows(1, 1), HEADER + row("1", 2025))
        traded = HEADER + row("1", 2025).replace(",AAA,", ",BBB,")

        summary, stored = ingest(HEADER + rows(1, 1), traded)

        assert "stale_rows_removed" not in first
        assert summary["stale_rows_removed"] == 1
        assert stored.metadata["stale_rows_removed"] == 1


class TestSkippedPlayerId:
    @pytest.mark.parametrize(
        ("bad", "player_id"),
        [
            pytest.param(row("7.0", games="x"), "7", id="readable"),
            pytest.param(row("", games="x"), None, id="blank"),
            pytest.param(row("seven"), None, id="not-a-number"),
            pytest.param(row("7").removesuffix("\n") + ",extra\n", None, id="long"),
            pytest.param("7,2024,Player,AAA,C,all\n", None, id="short"),
        ],
    )
    def test_it_is_kept_only_when_it_can_be_trusted(self, build_run, bad, player_id):
        run = build_run(
            Feed(historical=HEADER + row("1") + bad, current=HEADER + row("2", 2025))
        )

        summary = run.service.ingest()

        (skip,) = run.repository.snapshots[0].quality[0].skipped
        assert skip.player_id == player_id
        assert summary.counts.records_skipped == 1
