"""Source quality invariants checked before any persistence."""

from collections.abc import Iterable, Mapping, Sequence
import csv
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import io
from math import isfinite

from pydantic import BaseModel, ValidationError

from app.ingestor.pipeline.domain import (
    DataQualityReport,
    PlayerKind,
    RowSkip,
)
from app.ingestor.pipeline.errors import (
    IngestionValidationError,
    RowCountViolation,
    DuplicateRatioViolation,
    RowValueViolation,
    ColumnViolation,
    SeasonCoverageViolation,
    StatConsistencyViolation,
    PayloadViolation,
    OptionsViolation,
)
from app.ingestor.pipeline.schemas import validate_payload
from app.ingestor.pipeline.util import (
    parse_number,
    parse_strict_integer,
)


@dataclass(slots=True, kw_only=True, frozen=True)
class DuplicateRatioPolicy:
    maximum: float

    def find_violation(
        self, report: DataQualityReport
    ) -> DuplicateRatioViolation | None:
        if report.duplicate_ratio > self.maximum:
            return DuplicateRatioViolation(
                source=report.source,
                actual=report.duplicate_ratio,
                maximum=self.maximum,
            )
        return None


def find_quality_violation(
    report: DataQualityReport, *, minimum_rows: int, maximum_duplicate_ratio: float
) -> RowCountViolation | DuplicateRatioViolation | None:
    if violation := CountPolicy(
        source=report.source, minimum=minimum_rows
    ).find_violation(report.records_valid):
        return violation
    return DuplicateRatioPolicy(maximum=maximum_duplicate_ratio).find_violation(report)


@dataclass(slots=True, kw_only=True, frozen=True)
class RowPolicy:
    source: str
    required_fields: tuple[str, ...]
    grain_fields: tuple[str, ...]
    season_field: str = "season"
    expected_seasons: tuple[int, ...] = ()
    integer_fields: frozenset[str] = frozenset()
    numeric_fields: frozenset[str] = frozenset()

    def find_row_violation(
        self, row: Mapping[str, object], line: int
    ) -> IngestionValidationError | None:
        missing = tuple(
            field
            for field in self.required_fields
            if row.get(field) is None
            or (isinstance(row.get(field), str) and str(row[field]).strip() == "")
        )
        if len(missing) > 0:
            return RowValueViolation(
                source=self.source,
                row=line,
                field=", ".join(missing),
                reason="has null required fields",
            )
        violations = (
            self.find_numeric_violation(row.get(field), line, field)
            for field in sorted(self.numeric_fields | self.integer_fields)
        )
        if violation := next(
            (value for value in violations if value is not None), None
        ):
            return violation
        season = parse_strict_integer(row.get(self.season_field))
        if season is None or not 1900 <= season <= 2200:
            return RowValueViolation(
                source=self.source,
                row=line,
                field=self.season_field,
                reason=f"has invalid {self.season_field}: {row.get(self.season_field)!r}",
            )
        return None

    def find_numeric_violation(
        self, value: object, line: int, field: str
    ) -> IngestionValidationError | None:
        if value in (None, "", "NA", "N/A"):
            return None
        try:
            parsed = Decimal(str(value))
        except (InvalidOperation, ValueError, TypeError):
            parsed = Decimal("NaN")
        if not parsed.is_finite() or (
            field in self.integer_fields and parsed != parsed.to_integral_value()
        ):
            number_type = "integer" if field in self.integer_fields else "number"
            return RowValueViolation(
                source=self.source,
                row=line,
                field=field,
                reason=f"must be a finite {number_type}",
            )
        return None


def build_row_grain(row: Mapping[str, object], policy: RowPolicy) -> tuple[str, ...]:
    """Identify the rows that replace one another."""
    return tuple(
        str(integer)
        if field in policy.integer_fields
        and (integer := parse_strict_integer(row.get(field))) is not None
        else str("" if row.get(field) is None else row[field]).strip().upper()
        for field in policy.grain_fields
    )


def find_coverage_violation(
    seasons: Iterable[int], policy: RowPolicy
) -> SeasonCoverageViolation | None:
    missing = tuple(sorted(set(policy.expected_seasons) - set(seasons)))
    if len(missing) > 0:
        return SeasonCoverageViolation(source=policy.source, seasons=missing)
    return None


@dataclass(slots=True, kw_only=True, frozen=True)
class CsvFile:
    """One parsed CSV file and the text its rows came from."""

    source: str
    text: str
    rows: tuple[Mapping[str, object], ...]


def find_record_lines(text: str) -> tuple[int, ...]:
    """Return the line each data row starts on, counting the header's as line 1."""
    reader = csv.reader(io.StringIO(text))
    next(reader, None)
    lines: list[int] = []
    start = reader.line_num + 1
    for record in reader:
        # A blank line holds no row, as in DictReader.
        if record:
            lines.append(start)
        start = reader.line_num + 1
    return tuple(lines)


def find_rejected_fields(
    violation: PayloadViolation, schema: type[BaseModel]
) -> tuple[str, ...]:
    """Name the schema's fields that failed, never anything read from the row."""
    cause = violation.__cause__
    assert isinstance(cause, ValidationError)
    failed = {
        name
        for issue in cause.errors(include_input=False, include_url=False)
        for name in issue["loc"][:1]
    }
    return tuple(name for name in schema.model_fields if name in failed)


def find_skipped_player(row: Mapping[str, object]) -> str | None:
    """Return the player id of a rejected row, if its columns can be trusted."""
    # A row of the wrong width may have shifted another value into the id column.
    if None in row or None in row.values():
        return None
    player_id = parse_strict_integer(row.get("playerId"))
    return None if player_id is None else str(player_id)


def validate_model_rows(
    files: Sequence[CsvFile], policy: RowPolicy, schema: type[BaseModel]
) -> tuple[tuple[dict[str, object], ...], DataQualityReport]:
    """Check each row with the schema alone, skipping and reporting the bad ones.

    Only the policy's grain and required columns apply, not its per-row checks.
    Season coverage is left to the caller, so skips can be reported before it fails.
    """
    records_read = sum(len(file.rows) for file in files)
    if records_read == 0:
        raise PayloadViolation(source=policy.source, reason="source returned no rows")
    for file in files:
        if len(file.rows) > 0:
            missing = tuple(
                sorted(set(policy.required_fields) - set(file.rows[0].keys()))
            )
            if len(missing) > 0:
                raise ColumnViolation(source=file.source, columns=missing)
    deduplicated: dict[tuple[str, ...], dict[str, object]] = {}
    seasons: set[int] = set()
    skipped: list[RowSkip] = []
    good = 0
    for file in files:
        rejected: list[tuple[int, str, tuple[str, ...]]] = []
        for index, source_row in enumerate(file.rows):
            row = dict(source_row)
            # parse_csv keeps the values beyond the header under the None key.
            if None in source_row:
                reason = "row has more values than the header"
                rejected.append((index, reason, ("row_width",)))
                continue
            try:
                validate_payload(row, schema, source=file.source)
            except PayloadViolation as violation:
                fields = find_rejected_fields(violation, schema)
                rejected.append((index, violation.reason, fields))
                continue
            season = parse_strict_integer(row.get(policy.season_field))
            assert season is not None
            seasons.add(season)
            deduplicated[build_row_grain(row, policy)] = row
            good += 1
        if len(rejected) > 0:
            lines = find_record_lines(file.text)
            skipped.extend(
                RowSkip(
                    source=file.source,
                    line=lines[index],
                    reason=reason,
                    fields=fields,
                    player_id=find_skipped_player(file.rows[index]),
                )
                for index, reason, fields in rejected
            )
    valid = tuple(deduplicated.values())
    return valid, DataQualityReport(
        source=policy.source,
        records_read=records_read,
        records_valid=len(valid),
        duplicate_records=good - len(valid),
        seasons=tuple(sorted(seasons)),
        skipped=tuple(skipped),
    )


def validate_rows(
    rows: Iterable[Mapping[str, object]], policy: RowPolicy
) -> tuple[tuple[dict[str, object], ...], DataQualityReport]:
    materialized = tuple(dict(row) for row in rows)
    if len(materialized) == 0:
        raise PayloadViolation(source=policy.source, reason="source returned no rows")
    available = set().union(*(row.keys() for row in materialized))
    missing = tuple(sorted(set(policy.required_fields) - available))
    if len(missing) > 0:
        raise ColumnViolation(source=policy.source, columns=missing)
    deduplicated: dict[tuple[str, ...], dict[str, object]] = {}
    seasons: set[int] = set()
    for line, row in enumerate(materialized, start=2):
        if violation := policy.find_row_violation(row, line):
            raise violation
        season = parse_strict_integer(row.get(policy.season_field))
        assert season is not None
        seasons.add(season)
        deduplicated[build_row_grain(row, policy)] = row
    if violation := find_coverage_violation(seasons, policy):
        raise violation
    valid = tuple(deduplicated.values())
    return valid, DataQualityReport(
        source=policy.source,
        records_read=len(materialized),
        records_valid=len(valid),
        duplicate_records=len(materialized) - len(valid),
        seasons=tuple(sorted(seasons)),
    )


# Since 2022-23 the NHL counts up to two goals against per goalie season that
# have no recorded shot on goal, so saves plus goalsAgainst can exceed
# shotsAgainst by that much. It never falls short.
GOALS_WITHOUT_SHOT_LIMIT = 2


def find_stat_violation(
    kind: PlayerKind, row: Mapping[str, object], *, source: str
) -> StatConsistencyViolation | None:
    fields = (
        ("points", "goals", "assists")
        if kind is PlayerKind.SKATER
        else ("shotsAgainst", "saves", "goalsAgainst")
    )
    total, first, second = (
        parse_number(row.get(field), integer=True) for field in fields
    )
    if (
        total is not None
        and first is not None
        and second is not None
        and not 0
        <= first + second - total
        <= (0 if kind is PlayerKind.SKATER else GOALS_WITHOUT_SHOT_LIMIT)
    ):
        equation = (
            "points must equal goals plus assists"
            if kind is PlayerKind.SKATER
            else "shotsAgainst must equal saves plus goalsAgainst, "
            f"less at most {GOALS_WITHOUT_SHOT_LIMIT} goals without a shot"
        )
        return StatConsistencyViolation(
            source=source, player_id=row.get("playerId"), equation=equation
        )
    return None


@dataclass(slots=True, kw_only=True, frozen=True)
class CountPolicy:
    source: str
    minimum: int

    def find_violation(self, actual: int) -> RowCountViolation | None:
        if actual < self.minimum:
            return RowCountViolation(
                source=self.source, actual=actual, minimum=self.minimum
            )
        return None


def find_quality_options_violation(
    minimum_rows: int, maximum_duplicate_ratio: float
) -> OptionsViolation | None:
    if (
        minimum_rows < 0
        or not isfinite(maximum_duplicate_ratio)
        or not 0 <= maximum_duplicate_ratio <= 1
    ):
        return OptionsViolation(
            reason="minimum rows must be nonnegative and duplicate ratio must be finite between zero and one"
        )
    return None
