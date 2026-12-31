"""MoneyPuckRow by itself rejects every value a MoneyPuck run skips a row for."""

import csv
from dataclasses import dataclass
import io

import pytest

from app.ingestor.pipeline.domain import PlayerKind
from app.ingestor.pipeline.errors import PayloadViolation
from app.ingestor.pipeline.schemas import MoneyPuckRow, validate_payload
from app.ingestor.pipeline.tests.fakes import MemorySourceClient
from app.ingestor.sources.moneypuck.client import MoneyPuckService
from app.ingestor.sources.moneypuck.rules import MoneyPuckOptions
from app.ingestor.sources.moneypuck.tests.fakes import (
    MemoryMoneyPuckRepository,
    land_as_new,
)

REQUIRED_FIELDS = (
    "playerId",
    "season",
    "name",
    "situation",
    "games_played",
    "icetime",
)
VALID_ROW = {
    "playerId": "8478402",
    "season": "2024",
    "name": "Fixture Player",
    "situation": "all",
    "games_played": "76",
    "icetime": "98765",
    "team": "EDM",
    "position": "C",
}

# Raw CSV values a run skips the row for. None is a row too short to reach the column.
REJECTED = (
    *(
        pytest.param(field, value, id=f"{field}-{label}")
        for field in REQUIRED_FIELDS
        for label, value in (("empty", ""), ("spaces", " \t "), ("short-row", None))
    ),
    # str.strip() calls U+001C to U+001F blank; a regex \s does not.
    pytest.param("name", "\x1c", id="name-file-separator"),
    pytest.param("name", " \x1f\xa0", id="name-unit-separator-among-spaces"),
    pytest.param("name", "\xa0", id="name-no-break-space"),
    pytest.param("situation", "\x1d", id="situation-group-separator"),
    pytest.param("situation", "\x1e", id="situation-record-separator"),
    pytest.param("playerId", "NA", id="playerId-NA"),
    pytest.param("playerId", "N/A", id="playerId-N/A"),
    pytest.param("playerId", "abc", id="playerId-text"),
    pytest.param("playerId", "8478402.5", id="playerId-fraction"),
    pytest.param("playerId", "nan", id="playerId-nan"),
    pytest.param("playerId", "inf", id="playerId-inf"),
    pytest.param("season", "NA", id="season-NA"),
    pytest.param("season", "N/A", id="season-N/A"),
    pytest.param("season", "abc", id="season-text"),
    pytest.param("season", "2024.5", id="season-fraction"),
    pytest.param("season", "nan", id="season-nan"),
    pytest.param("season", "inf", id="season-inf"),
    pytest.param("season", "1899", id="season-below-1900"),
    pytest.param("season", "2201", id="season-above-2200"),
    pytest.param("games_played", "NA", id="games_played-NA"),
    pytest.param("games_played", "N/A", id="games_played-N/A"),
    pytest.param("games_played", "abc", id="games_played-text"),
    pytest.param("games_played", "15.5", id="games_played-fraction"),
    pytest.param("games_played", "-1", id="games_played-negative"),
    pytest.param("games_played", "nan", id="games_played-nan"),
    pytest.param("games_played", "inf", id="games_played-inf"),
    pytest.param("icetime", "NA", id="icetime-NA"),
    pytest.param("icetime", "N/A", id="icetime-N/A"),
    pytest.param("icetime", "abc", id="icetime-text"),
    pytest.param("icetime", "nan", id="icetime-nan"),
    pytest.param("icetime", "inf", id="icetime-inf"),
    pytest.param("icetime", "-inf", id="icetime-negative-inf"),
    pytest.param("icetime", "1e400", id="icetime-overflows-float"),
    pytest.param("icetime", "-0.5", id="icetime-negative"),
)

# Raw CSV values a run writes, with the value the model reads from each.
ACCEPTED = (
    pytest.param("playerId", " 8478402 ", 8478402, id="playerId-padded"),
    pytest.param("playerId", "8478402.0", 8478402, id="playerId-decimal-zero"),
    pytest.param("playerId", "0", 0, id="playerId-zero"),
    pytest.param("playerId", "-1", -1, id="playerId-negative"),
    pytest.param("season", "2024.0", 2024, id="season-decimal-zero"),
    pytest.param("season", " 2024 ", 2024, id="season-padded"),
    pytest.param("season", "1900", 1900, id="season-lowest"),
    pytest.param("season", "2200", 2200, id="season-highest"),
    pytest.param("name", "NA", "NA", id="name-NA"),
    pytest.param("name", "N/A", "N/A", id="name-N/A"),
    pytest.param("name", " A ", " A ", id="name-padding-kept"),
    pytest.param("name", "\x1cA", "\x1cA", id="name-separator-beside-text"),
    pytest.param("situation", "NA", "NA", id="situation-NA"),
    pytest.param("situation", "N/A", "N/A", id="situation-N/A"),
    pytest.param("games_played", "0", 0, id="games_played-zero"),
    pytest.param("games_played", "15.0", 15, id="games_played-decimal-zero"),
    pytest.param("games_played", " 15 ", 15, id="games_played-padded"),
    pytest.param("icetime", "0", 0.0, id="icetime-zero"),
    pytest.param("icetime", "-0.0", 0.0, id="icetime-negative-zero"),
    pytest.param("icetime", " 1200.5 ", 1200.5, id="icetime-padded-fraction"),
    pytest.param("icetime", "1_000", 1000.0, id="icetime-underscore"),
    pytest.param("team", "", "", id="team-empty"),
    pytest.param("team", None, None, id="team-short-row"),
    pytest.param("position", "", "", id="position-empty"),
    pytest.param("position", None, None, id="position-short-row"),
)


@dataclass(slots=True, kw_only=True, frozen=True)
class Run:
    service: MoneyPuckService
    repository: MemoryMoneyPuckRepository


def write_csv(row: dict[str, str | None], last: str) -> str:
    """Put one column last, so that a None value there leaves the row short."""
    columns = [column for column in row if column != last] + [last]
    text = io.StringIO()
    writer = csv.writer(text)
    writer.writerow(columns)
    writer.writerow([row[column] for column in columns if row[column] is not None])
    return text.getvalue()


class TestModelAlone:
    @pytest.mark.parametrize(("field", "value"), REJECTED)
    def test_a_rejected_value_is_refused_naming_only_its_field(self, field, value):
        with pytest.raises(PayloadViolation) as failure:
            validate_payload(
                {**VALID_ROW, field: value}, MoneyPuckRow, source="MoneyPuck skater"
            )
        assert failure.value.reason.startswith(
            f"source response does not match MoneyPuckRow: {field}: "
        )
        assert "; " not in failure.value.reason

    @pytest.mark.parametrize("field", REQUIRED_FIELDS)
    def test_an_absent_required_field_is_refused(self, field):
        row = {key: value for key, value in VALID_ROW.items() if key != field}
        with pytest.raises(PayloadViolation) as failure:
            validate_payload(row, MoneyPuckRow, source="MoneyPuck skater")
        assert failure.value.reason == (
            f"source response does not match MoneyPuckRow: {field}: Field required"
        )

    @pytest.mark.parametrize(("field", "value", "parsed"), ACCEPTED)
    def test_an_accepted_value_is_read_unchanged(self, field, value, parsed):
        model = validate_payload(
            {**VALID_ROW, field: value}, MoneyPuckRow, source="MoneyPuck skater"
        )
        result = getattr(model, field)
        assert (result, type(result)) == (parsed, type(parsed))


class TestWholeRun:
    """The same table through the service: one probe row among valid rows."""

    @pytest.fixture
    def build_run(self, tmp_path):
        def build(field: str, value: str | None) -> Run:
            companion = write_csv(
                {**VALID_ROW, "playerId": "999", "season": "2020"}, "position"
            )
            skaters = tmp_path / "skaters.csv"
            goalies = tmp_path / "goalies.csv"
            skaters.write_text(companion, encoding="utf-8", newline="")
            goalies.write_text(companion, encoding="utf-8", newline="")
            options = MoneyPuckOptions(
                skater_file=skaters,
                goalie_file=goalies,
                expected_seasons=(),
                minimum_rows_per_kind=0,
                maximum_duplicate_ratio=0.0,
                maximum_skipped_ratio=1.0,
            )
            client = MemorySourceClient(
                csv_files={
                    options.current_urls(PlayerKind.SKATER)[0]: write_csv(
                        {**VALID_ROW, field: value}, field
                    ),
                    options.current_urls(PlayerKind.GOALIE)[0]: ",".join(VALID_ROW)
                    + "\n",
                }
            )
            repository = MemoryMoneyPuckRepository()
            return Run(
                service=MoneyPuckService(
                    client=client,
                    repository=repository,
                    options=options,
                    land=land_as_new,
                ),
                repository=repository,
            )

        return build

    @pytest.mark.parametrize(("field", "value"), REJECTED)
    def test_a_rejected_value_is_not_written_and_is_reported(
        self, build_run, field, value
    ):
        run = build_run(field, value)
        run.service.ingest()
        snapshot = run.repository.snapshots[0]
        # Only the two companion rows are written.
        assert [row.external_id for row in snapshot.rows] == ["999", "999"]
        (skip,) = [skip for report in snapshot.quality for skip in report.skipped]
        assert (skip.source, skip.line) == ("MoneyPuck skater current", 2)
        assert skip.reason.startswith(
            f"source response does not match MoneyPuckRow: {field}: "
        )

    @pytest.mark.parametrize(("field", "value", "parsed"), ACCEPTED)
    def test_an_accepted_value_is_written(self, build_run, field, value, parsed):
        run = build_run(field, value)
        run.service.ingest()
        assert len(run.repository.snapshots[0].rows) == 3
