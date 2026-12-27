"""CapWages active index and profile normalization without persistence."""

import re
from collections.abc import Iterable
from dataclasses import replace
from datetime import date
from decimal import ROUND_HALF_EVEN

from app.ingestor.pipeline.contracts.domain import (
    ActivePlayer,
    ParsedContract,
)
from app.ingestor.pipeline.contracts.errors import (
    ActiveContractError,
    ActiveSeasonSequenceError,
    CapSpaceParseError,
    ContractDocumentError,
    DocumentFailure,
    ProfileSlugError,
)
from app.ingestor.pipeline.contracts.schemas import (
    parse_source_document,
    validate_page,
)
from app.ingestor.pipeline.contracts.schemas.contracts import (
    parse_mapping_contract,
    extract_mapping_rows,
    extract_page_player,
    find_uncounted_season_years,
)
from app.ingestor.pipeline.contracts.util import (
    clean_text,
    parse_optional_text,
)
from app.ingestor.pipeline.errors import RowCountViolation
from app.ingestor.pipeline.schemas import BoundaryModel
from app.ingestor.pipeline.util import build_player_slug
from pydantic import ValidationError, field_validator


def parse_capwages_birth_date(value: object) -> str | None:
    found = re.fullmatch(r"(\d{2})-(\d{1,2})-(\d{1,2})", clean_text(value))
    if found is None:
        return None
    year, month, day = map(int, found.groups())
    year += 1900 if year >= 30 else 2000
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


def require_text_cell(value: object) -> str | None:
    if value is not None and not isinstance(value, str):
        raise ValueError("cell must be text or empty")
    return value


class ActiveIndexRow(BoundaryModel):
    """One positional row of the CapWages active-player index."""

    name: str
    slug: str | None
    team: str
    position: str
    nationality: str | None = None
    birth_date: str | None = None

    @field_validator("name", "team", "position", mode="before")
    @classmethod
    def clean_cell(cls, value: object) -> str:
        return clean_text(require_text_cell(value))

    @field_validator("slug", "nationality", mode="before")
    @classmethod
    def clean_optional_cell(cls, value: object) -> str | None:
        return parse_optional_text(require_text_cell(value))

    @field_validator("birth_date", mode="before")
    @classmethod
    def parse_birth_date_cell(cls, value: object) -> str | None:
        return parse_capwages_birth_date(require_text_cell(value))

    @classmethod
    def from_cells(cls, cells: list[object]) -> "ActiveIndexRow":
        values = {
            "name": cells[0],
            "slug": cells[1],
            "team": cells[2],
            "position": cells[3],
        }
        if len(cells) > 7:
            values["nationality"] = cells[7]
        if len(cells) > 30:
            values["birth_date"] = cells[30]
        return cls.model_validate(values)


def parse_active_index(html: str, *, minimum_rows: int = 500) -> list[list[object]]:
    document = parse_source_document(html)
    pages = tuple(map(validate_page, document.next_data))
    rows = next(
        (page.playersArray for page in pages if page.playersArray is not None), None
    )
    if rows is None:
        raise ContractDocumentError(
            reason=DocumentFailure.INVALID_PAYLOAD,
            source="CapWages active-player page __NEXT_DATA__",
        )
    if len(rows) < minimum_rows:
        raise RowCountViolation(
            source="CapWages active-player list", actual=len(rows), minimum=minimum_rows
        )
    return rows


def parse_active_player(row: list[object]) -> ActivePlayer | None:
    if len(row) < 4 or clean_text(row[0]) == "":
        return None
    try:
        cells = ActiveIndexRow.from_cells(row)
    except ValidationError:
        return None
    slug = cells.slug
    if slug is None:
        slug = build_player_slug(cells.name)
        # "unknown" is the placeholder surname alone: no part of the name survived.
        if slug in {"", "unknown"}:
            return None
    return ActivePlayer(
        name=cells.name,
        slug=slug,
        team=cells.team,
        position=cells.position,
        nationality=cells.nationality,
        birth_date=cells.birth_date,
    )


def parse_active_players(
    rows: Iterable[list[object]], *, minimum_rows: int = 500
) -> tuple[ActivePlayer, ...]:
    players = tuple(
        player for row in rows if (player := parse_active_player(row)) is not None
    )
    if len(players) < minimum_rows:
        raise RowCountViolation(
            source="CapWages profile slugs", actual=len(players), minimum=minimum_rows
        )
    return players


def parse_active_profile(html: str, *, slug: str) -> tuple[ParsedContract, ...]:
    document = parse_source_document(html)
    player = next(
        (
            row
            for payload in document.next_data
            if len(row := extract_page_player(payload)) > 0
        ),
        None,
    )
    if player is None or "contracts" not in player:
        raise ContractDocumentError(
            reason=DocumentFailure.INVALID_PAYLOAD, source="CapWages profile"
        )
    page_slug = clean_text(player.get("slug"))
    if page_slug != "" and page_slug != slug:
        raise ProfileSlugError(expected=slug, actual=page_slug)
    return tuple(
        parse_active_contract(raw, slug=slug)
        for raw in extract_mapping_rows(player["contracts"])
    )


def parse_active_contract(raw: dict[str, object], *, slug: str) -> ParsedContract:
    try:
        contract = parse_mapping_contract(raw, rounding=ROUND_HALF_EVEN)
    except CapSpaceParseError as error:
        raise ActiveContractError(slug=slug, failure=error) from error
    years = tuple(row.season_start_year for row in contract.seasons)
    # Tolled and bought-out years have no season row but still fill the sequence.
    covered = sorted(set(years) | find_uncounted_season_years(raw))
    if len(set(years)) != len(years) or covered != list(
        range(covered[0], covered[-1] + 1)
    ):
        raise ActiveSeasonSequenceError(slug=slug, years=years)
    return replace(contract, term_years=len(years))
