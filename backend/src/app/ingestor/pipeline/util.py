"""Shared source normalization and stable snapshot serialization."""

from app.ingestor.pipeline.domain import (
    MoneyPuckSummary,
    NhlStatsSummary,
    RosterSummary,
    ScheduleSummary,
)

from datetime import date
from app.util.calendar import get_latest_started_season
from decimal import Decimal, InvalidOperation
from math import isfinite
import csv
import hashlib
import io
import json
import re
import unicodedata

from app.ingestor.pipeline.errors import (
    PayloadViolation,
)


def parse_season_start_year(as_of: date | None = None) -> int:
    value = date.today() if as_of is None else as_of
    return get_latest_started_season(value)


def order_team_abbreviations(value: object) -> tuple[str, ...]:
    return tuple(
        abbreviation
        for item in str("" if value is None else value).split(",")
        if (abbreviation := parse_team_abbreviation(item)) is not None
    )


def parse_team_abbreviation(value: object) -> str | None:
    if value is None:
        return None
    abbreviation = str(value).strip().upper()
    return (
        abbreviation
        if re.fullmatch(r"[A-Z]{2,4}", abbreviation) is not None
        and abbreviation not in {"ALL", "TOT"}
        else None
    )


def split_name(full_name: str) -> tuple[str, str]:
    name = " ".join(full_name.strip().split())
    if "," in name:
        last, first = (part.strip() for part in name.split(",", 1))
        return first, last
    first, separator, last = name.partition(" ")
    return first, last if separator != "" else "Unknown"


def normalize_position(value: object, goalie: bool = False) -> str | None:
    if goalie:
        return "G"
    text = str("" if value is None else value).upper().split(",", 1)[0].strip()
    return {"L": "LW", "R": "RW"}.get(
        text, text if text in {"C", "LW", "RW", "D", "G", "F"} else None
    )


def normalize_nationality(value: object) -> str | None:
    match = re.search(r"[A-Z]{3}", str("" if value is None else value).upper())
    return match.group(0) if match is not None else None


def parse_number(value: object, integer: bool = False) -> int | float | None:
    if value in (None, "", "NA", "N/A"):
        return None
    try:
        number = Decimal(str(value))
        if not number.is_finite():
            return None
        result = int(number) if integer else float(number)
        return result if isinstance(result, int) or isfinite(result) else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def parse_strict_integer(value: object) -> int | None:
    try:
        parsed = Decimal(str(value))
        if parsed.is_finite() and parsed == parsed.to_integral_value():
            return int(parsed)
    except (InvalidOperation, ValueError, TypeError):
        pass
    return None


def build_player_slug(name: str) -> str:
    first, last = split_name(name)
    ascii_name = (
        unicodedata.normalize("NFKD", f"{first} {last}")
        .encode("ascii", "ignore")
        .decode()
    )
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", ascii_name.lower())).strip("-")


def hash_source_row(row: dict[str, object]) -> str:
    encoded = json.dumps(
        row, sort_keys=True, separators=(",", ":"), default=str
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


def parse_csv(text: str, *, source: str) -> list[dict[str, object]]:
    # Strict, so a stray quote cannot silently swallow the rows that follow it.
    reader = csv.DictReader(io.StringIO(text), strict=True)
    try:
        fieldnames = reader.fieldnames
        if fieldnames is None:
            fieldnames = []
        duplicates = sorted({name for name in fieldnames if fieldnames.count(name) > 1})
        if len(duplicates) > 0:
            raise PayloadViolation(
                source=source, reason=f"duplicate CSV columns: {', '.join(duplicates)}"
            )
        rows = list(reader)
    except csv.Error as error:
        raise PayloadViolation(
            source=source, reason=f"malformed CSV: {error}"
        ) from error
    # Two stray quotes that pair up pass the strict reader and merge the rows
    # between them into one value, so no name or value may span lines.
    # An over-long row holds its extra values in a list under the None key.
    cells = [*fieldnames]
    for row in rows:
        for value in row.values():
            cells.extend(value if isinstance(value, list) else [value])
    if any("\n" in str(cell) or "\r" in str(cell) for cell in cells):
        raise PayloadViolation(
            source=source, reason="malformed CSV value contains a line break"
        )
    return rows


def decode_page(content: bytes, *, source: str) -> object:
    try:
        return json.loads(content)
    except ValueError as error:
        raise PayloadViolation(source=source, reason="response is not JSON") from error


def serialize_summary(
    summary: MoneyPuckSummary | NhlStatsSummary | RosterSummary | ScheduleSummary,
) -> dict[str, int | str | list[str]]:
    if isinstance(summary, RosterSummary):
        roster = {"teams": summary.teams, "active_players": summary.active_players}
        if summary.records_skipped > 0:
            # The zeros are stated, or the run record would add the skipped
            # payloads up as read and updated.
            roster |= {
                "records_read": 0,
                "records_created": 0,
                "records_updated": 0,
                "records_skipped": summary.records_skipped,
            }
        return roster
    dimensions = (
        {"games": summary.games}
        if isinstance(summary, ScheduleSummary)
        else {"skater": summary.skater, "goalie": summary.goalie}
    )
    reasons: dict[str, list[str]] = {}
    if isinstance(summary, MoneyPuckSummary):
        dimensions["players"] = summary.players
        if len(summary.skip_reasons) > 0:
            reasons["skip_reasons"] = list(summary.skip_reasons)
        if summary.stale_rows_removed > 0:
            dimensions["stale_rows_removed"] = summary.stale_rows_removed
    if isinstance(summary, NhlStatsSummary):
        dimensions["team_stints"] = summary.team_stints
    return {
        **dimensions,
        "records_read": summary.counts.records_read,
        "records_created": summary.counts.records_created,
        "records_updated": summary.counts.records_updated,
        "records_skipped": summary.counts.records_skipped,
        "reconciliation_policy": "retain_missing",
        **reasons,
    }
