"""Contract boundary regressions and generated amount/season inputs."""

from dataclasses import asdict, astuple, replace
from datetime import date
import json
from decimal import ROUND_HALF_EVEN, Decimal
from collections.abc import Callable
from pathlib import Path
from types import MappingProxyType

import pytest
from app.ingestor.pipeline.contracts.repository import http as profile_http
from app.ingestor.pipeline.contracts.domain import (
    AbsenceReason,
    ActivePlayer,
    Candidate,
    ContractsAbsent,
    ContractSeason,
    ContractsFound,
    ParsedContract,
    ProfileFailure,
    ProfileStatus,
)
from app.ingestor.pipeline.contracts.errors import (
    ActiveContractError,
    CapSpaceParseError,
    ContractDocumentError,
    DocumentFailure,
    MoneyFailure,
    MoneyParseError,
    ProfileSlugError,
    SeasonParseError,
    SigningDateParseError,
)
from app.ingestor.pipeline.errors import RowCountViolation
from app.ingestor.sources.capwages.parse import (
    parse_active_index,
    parse_active_player,
    parse_active_players,
    parse_active_profile,
)
from app.ingestor.pipeline.contracts.schemas.contracts import (
    find_uncounted_season_years,
    is_uncounted_season,
    parse_capspace_page,
    parse_mapping_contract,
    parse_mapping_season,
)
from app.ingestor.pipeline.contracts.tests.fixtures import (
    SavedResponse,
    SavedSession,
    read_contract_fixture,
)
from app.ingestor.pipeline.contracts.util import (
    parse_money_cents,
    parse_season_start_year,
    parse_signing_date,
)
from hypothesis import given
from app.ingestor.pipeline.contracts.tests.strategies import (
    currency_amounts,
    currency_examples,
    season_examples,
    CurrencyExample,
    SeasonExample,
)


class TestAmountAndSeasonProperties:
    @given(example=currency_examples())
    def test_currency_format_preserves_exact_cents(
        self, example: CurrencyExample
    ) -> None:
        assert parse_money_cents(example.text) == example.cents

    @given(amount=currency_amounts(negative=True))
    def test_negative_amounts_never_become_zero(self, amount: Decimal) -> None:
        with pytest.raises(MoneyParseError):
            parse_money_cents(amount)

    @given(example=season_examples())
    def test_short_and_full_seasons_agree_across_centuries(
        self, example: SeasonExample
    ) -> None:
        assert parse_season_start_year(example.short) == example.year
        assert parse_season_start_year(example.full) == example.year

    @pytest.fixture(
        params=(
            pytest.param("NaN", id="nan"),
            pytest.param("Infinity", id="infinity"),
            pytest.param("-Infinity", id="negative-infinity"),
            pytest.param("garbage", id="malformed"),
            pytest.param("1e999999", id="unrepresentable"),
        )
    )
    def invalid_amount(self, request: pytest.FixtureRequest) -> str:
        return request.param

    def test_invalid_money_is_a_structured_failure(self, invalid_amount: str) -> None:
        with pytest.raises(MoneyParseError) as failure:
            parse_money_cents(invalid_amount)
        assert failure.value.value == invalid_amount

    @pytest.fixture(
        params=(
            pytest.param("2020-22", id="nonconsecutive-short"),
            pytest.param("2020-2022", id="nonconsecutive-full"),
            pytest.param("1899-1900", id="before-supported-range"),
            pytest.param("2201-2202", id="after-supported-range"),
        )
    )
    def invalid_season(self, request: pytest.FixtureRequest) -> str:
        return request.param

    def test_invalid_seasons_are_rejected(self, invalid_season: str) -> None:
        with pytest.raises(CapSpaceParseError):
            parse_season_start_year(invalid_season)


class TestSigningDates:
    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            pytest.param("2024-08-20", date(2024, 8, 20), id="iso"),
            pytest.param("8/20/2024", date(2024, 8, 20), id="slashes"),
            pytest.param("Aug 20, 2024", date(2024, 8, 20), id="comma"),
            pytest.param("Aug. 20 2024", date(2024, 8, 20), id="abbreviation-no-comma"),
            pytest.param("August 23 2024", date(2024, 8, 23), id="month-no-comma"),
            pytest.param("August 2024", None, id="month-only-is-unknown"),
            pytest.param("", None, id="blank"),
        ],
    )
    def test_capwages_formats_parse(self, text: str, expected: date | None) -> None:
        assert parse_signing_date(text) == expected

    @pytest.mark.parametrize(
        "text", ["Smarch 2024", "Aug 32 2024", "2024", "sometime in August"]
    )
    def test_unrecognized_dates_still_fail(self, text: str) -> None:
        with pytest.raises(SigningDateParseError):
            parse_signing_date(text)


class TestContractSourceShapes:
    @pytest.fixture(
        params=(
            pytest.param('{"props":null}', id="null-props"),
            pytest.param(
                '{"props":{"pageProps":{"player":[]}}}', id="wrong-player-shape"
            ),
            pytest.param('{"contracts":[{}]}', id="contract-without-seasons"),
            pytest.param(
                '{"contracts":[{"details":[{"season":"2020-21","capHit":"NaN"}]}]}',
                id="invalid-cap-hit",
            ),
            pytest.param(
                '{"contracts":[{"value":"negative","details":[{"season":"2020-21","capHit":"1"}]}]}',
                id="invalid-total-value",
            ),
            pytest.param(
                '{"contracts":[{"details":[{"season":"2020-21","capHit":"1"},{"season":"2021-22","capHit":"-2"}]}]}',
                id="partially-malformed-contract",
            ),
        )
    )
    def malformed_html(self, request: pytest.FixtureRequest) -> str:
        raw = json.loads(request.param)
        payload = raw if "props" in raw else {"props": {"pageProps": {"player": raw}}}
        return (
            '<h1>Contract History</h1><script type="application/json" id="__NEXT_DATA__">'
            + json.dumps(payload)
            + "</script>"
        )

    def test_malformed_profiles_are_not_reported_as_absence(
        self, malformed_html: str
    ) -> None:
        with pytest.raises(CapSpaceParseError):
            parse_capspace_page(malformed_html)

    @pytest.fixture
    def empty_profile(self) -> str:
        return '<script id="__NEXT_DATA__">{"props":{"pageProps":{"player":{"nhlId":123,"contracts":[]}}}}</script>'

    def test_explicit_empty_json_profile_is_legitimate_absence(
        self, empty_profile: str
    ) -> None:
        assert parse_capspace_page(empty_profile, expected_nhl_id="123") == ()
        assert parse_active_profile(empty_profile, slug="fixture") == ()

    @pytest.fixture
    def malformed_table(self) -> str:
        return "<h1>Contract History</h1><article><div>Total Value: $-1 | Seasons: 1</div><table><tr><td>Season</td><td>Cap Hit</td></tr><tr><td>2020-21</td><td>$1</td></tr></table></article>"

    def test_invalid_table_metadata_cannot_be_silently_dropped(
        self, malformed_table: str
    ) -> None:
        with pytest.raises(MoneyParseError):
            parse_capspace_page(malformed_table)

    @pytest.fixture
    def half_cent_profile(self) -> str:
        return '<script id="__NEXT_DATA__">{"props":{"pageProps":{"player":{"slug":"fixture","contracts":[{"value":"0.005","details":[{"season":"2020-21","capHit":"0.005"}]}]}}}}</script>'

    def test_each_source_retains_its_existing_rounding(
        self, half_cent_profile: str
    ) -> None:
        historical = parse_capspace_page(half_cent_profile)[0]
        active = parse_active_profile(half_cent_profile, slug="fixture")[0]
        assert historical.total_value_cents == historical.seasons[0].cap_hit_cents == 1
        assert active.total_value_cents == active.seasons[0].cap_hit_cents == 0

    @pytest.fixture
    def uncounted_season_profile(self) -> str:
        details = [
            {"season": "2021-22", "capHit": "$1,525,000"},
            {"season": "2022-23", "capHit": "TOLLED/POSTPONED SEASON"},
            {"season": "2023-24", "capHit": "$1,525,000"},
            {
                "season": "2024-25",
                "capHit": "",
                "buyout": {"teamName": "Columbus Blue Jackets", "capHit": "$891,667"},
            },
        ]
        payload = {
            "props": {
                "pageProps": {
                    "player": {
                        "slug": "fixture",
                        "contracts": [{"value": "$3,050,000", "details": details}],
                    }
                }
            }
        }
        return f'<script id="__NEXT_DATA__">{json.dumps(payload)}</script>'

    def test_tolled_and_bought_out_seasons_are_not_contract_seasons(
        self, uncounted_season_profile: str
    ) -> None:
        (contract,) = parse_active_profile(uncounted_season_profile, slug="fixture")
        assert [season.season_start_year for season in contract.seasons] == [
            2021,
            2023,
        ]
        assert contract.term_years == 2

    def test_empty_cap_hit_without_a_buyout_still_fails(self) -> None:
        payload = {
            "props": {
                "pageProps": {
                    "player": {
                        "slug": "fixture",
                        "contracts": [
                            {
                                "value": "$1",
                                "details": [{"season": "2021-22", "capHit": ""}],
                            }
                        ],
                    }
                }
            }
        }
        with pytest.raises(ActiveContractError, match="missing_cap_hit"):
            parse_active_profile(
                f'<script id="__NEXT_DATA__">{json.dumps(payload)}</script>',
                slug="fixture",
            )

    @pytest.fixture
    def nullable_alias_profile(self) -> str:
        payload = {
            "props": {
                "pageProps": {
                    "player": {"nhlId": 123},
                    "person": {
                        "contracts": [
                            {
                                "type": None,
                                "contractType": "ELC",
                                "value": 0,
                                "totalValue": 500,
                                "term": None,
                                "termYears": 1,
                                "signingDate": None,
                                "signed_on": "2020-07-01",
                                "details": None,
                                "seasons": [{"season": "2020-21", "capHit": "$1"}],
                            }
                        ]
                    },
                }
            }
        }
        return '<script id="__NEXT_DATA__">' + json.dumps(payload) + "</script>"

    def test_nullable_aliases_preserve_zero_and_person_contracts(
        self, nullable_alias_profile: str
    ) -> None:
        contract = parse_capspace_page(nullable_alias_profile, expected_nhl_id="123")[0]
        assert contract.total_value_cents == 0
        assert contract.term_years == 1
        assert contract.contract_type == "ELC"
        assert contract.signed_on is not None
        assert contract.signed_on.isoformat() == "2020-07-01"

    def test_active_profile_rejects_a_different_slug(
        self, half_cent_profile: str
    ) -> None:
        with pytest.raises(ProfileSlugError):
            parse_active_profile(half_cent_profile, slug="someone-else")

    def test_active_profile_rejects_malformed_contracts(
        self, malformed_html: str
    ) -> None:
        with pytest.raises((ActiveContractError, ContractDocumentError)):
            parse_active_profile(malformed_html, slug="fixture")

    def test_active_index_requires_an_explicit_index(self, empty_profile: str) -> None:
        with pytest.raises(ContractDocumentError):
            parse_active_index(empty_profile, minimum_rows=0)


class TestProfileOutcomes:
    @pytest.fixture
    def candidate(self) -> Candidate:
        return Candidate(
            player_id=7,
            first_name="Pavel",
            last_name="Datsyuk",
            nhl_id="8467514",
            missing_seasons=(2008,),
        )

    @pytest.fixture(
        params=(
            pytest.param("84675140", id="id-prefix-redirect"),
            pytest.param("123", id="different-player-redirect"),
        )
    )
    def redirected_session(self, request: pytest.FixtureRequest) -> SavedSession:
        source = Path(__file__).parent.joinpath(
            "fixtures", "ingestion", "capspace_datsyuk.html"
        )
        return SavedSession(
            response=SavedResponse(
                status_code=200,
                headers=MappingProxyType({}),
                text=source.read_text(encoding="utf-8"),
                url=f"https://cap-space.com/person/nhl:{request.param}",
            )
        )

    def test_redirected_identity_is_a_failure(
        self, candidate: Candidate, redirected_session: SavedSession
    ) -> None:
        result = profile_http.fetch_profile(redirected_session, candidate)
        assert isinstance(result.outcome, ProfileFailure)
        assert result.status is ProfileStatus.PARSE_FAILED
        assert result.contracts == ()

    @pytest.fixture(
        params=(
            pytest.param("<h1>Contract History</h1>", id="explicit-absence"),
            pytest.param("<h1>Unknown markup</h1>", id="unrecognized-markup"),
        )
    )
    def session(self, request: pytest.FixtureRequest) -> SavedSession:
        return SavedSession(
            response=SavedResponse(
                status_code=200,
                headers=MappingProxyType({}),
                text=request.param,
                url="https://cap-space.com/person/nhl:8467514",
            )
        )

    def test_absence_and_failure_are_distinct(
        self, candidate: Candidate, session: SavedSession
    ) -> None:
        result = profile_http.fetch_profile(session, candidate)
        assert not isinstance(result.outcome, ContractsFound)
        if isinstance(result.outcome, ContractsAbsent):
            assert result.outcome.reason is AbsenceReason.NO_CONTRACTS
            assert result.error is None
            return
        assert isinstance(result.outcome, ProfileFailure)
        assert result.error is not None


class TestLiveCapSpaceMarkup:
    """Live pages name the contract type in a ``strong.underbar``, not a heading."""

    def test_contract_type_and_entry_level_come_from_the_underbar(self):
        current, entry = parse_capspace_page(
            read_contract_fixture("capspace_live_markup.html")
        )

        assert current.contract_type == "Thirty-Five+ Contract (Extension"
        assert current.is_entry_level is False
        assert current.signed_on == date(2024, 9, 16)
        assert [
            (season.season_start_year, season.cap_hit_cents, season.clause)
            for season in current.seasons
        ] == [(2025, 870_000_000, "NMC"), (2026, 870_000_000, "NMC")]
        assert entry.contract_type == "Entry Level Contract"
        assert entry.is_entry_level is True
        assert entry.term_years == 3


def build_index_row(
    name: object = "Jane Doe",
    slug: object = "jane-doe",
    team: object = "AAA",
    position: object = "C",
    *,
    length: int = 4,
    nationality: object = None,
    birth_date: object = None,
) -> list[object]:
    cells: list[object] = [name, slug, team, position] + [None] * 36
    cells[7] = nationality
    cells[30] = birth_date
    return cells[:length]


def build_expected_player(
    name: str = "Jane Doe",
    slug: str = "jane-doe",
    team: str = "AAA",
    position: str = "C",
    nationality: str | None = None,
    birth_date: str | None = None,
) -> ActivePlayer:
    return ActivePlayer(
        name=name,
        slug=slug,
        team=team,
        position=position,
        nationality=nationality,
        birth_date=birth_date,
    )


def assert_parses_to(row: list[object], expected: ActivePlayer) -> None:
    player = parse_active_player(row)
    assert player == expected
    assert [type(value) for value in astuple(player)] == [
        type(value) for value in astuple(expected)
    ]


class TestActiveIndexRows:
    """What the CapWages index parser does today with odd parsed-JSON cells."""

    @pytest.mark.parametrize(
        "row",
        [
            pytest.param([], id="length-0"),
            pytest.param(build_index_row(length=1), id="length-1"),
            pytest.param(build_index_row(length=2), id="length-2"),
            pytest.param(build_index_row(length=3), id="length-3"),
            pytest.param(build_index_row(name=None), id="name-none"),
            pytest.param(build_index_row(name=""), id="name-empty"),
            pytest.param(
                build_index_row(name=" \t\xa0\u2003\u3000\n "), id="name-whitespace"
            ),
            pytest.param(
                build_index_row(name="\u738b \u4f1f", slug=None),
                id="two-word-non-ascii-name-without-slug",
            ),
            pytest.param(
                build_index_row(name=",", slug=" "), id="comma-name-blank-slug"
            ),
            pytest.param(
                build_index_row(name="\u674e", slug=None),
                id="single-word-non-ascii-name-without-slug",
            ),
            pytest.param(
                build_index_row(name="\u200b", slug=None),
                id="zero-width-space-name-without-slug",
            ),
        ],
    )
    def test_row_is_skipped(self, row: list[object]) -> None:
        assert parse_active_player(row) is None

    @pytest.mark.parametrize(
        ("name", "text", "slug"),
        [
            pytest.param(
                "  Jane \xa0\t Doe\u3000\n", "Jane Doe", "jane-doe", id="odd-space"
            ),
            pytest.param("Doe, Jane", "Doe, Jane", "jane-doe", id="last-comma-first"),
            pytest.param("Pele", "Pele", "pele-unknown", id="single-word"),
        ],
    )
    def test_name_cell_is_cleaned_and_slugged(
        self, name: str, text: str, slug: str
    ) -> None:
        assert_parses_to(
            build_index_row(name=name, slug=None),
            build_expected_player(name=text, slug=slug),
        )

    @pytest.mark.parametrize(
        ("cell", "slug"),
        [
            pytest.param(None, "jane-doe", id="none-falls-back"),
            pytest.param("", "jane-doe", id="empty-falls-back"),
            pytest.param(" \t\xa0 ", "jane-doe", id="whitespace-falls-back"),
            pytest.param("  Some\xa0 Slug ", "Some Slug", id="collapsed-not-slugified"),
        ],
    )
    def test_slug_cell_is_used_or_replaced(self, cell: str | None, slug: str) -> None:
        assert_parses_to(
            build_index_row(name="Jane Doe", slug=cell),
            build_expected_player(slug=slug),
        )

    @pytest.mark.parametrize(
        "column", ["name", "slug", "team", "position", "nationality", "birth_date"]
    )
    @pytest.mark.parametrize(
        "cell",
        [
            pytest.param(0, id="int-zero"),
            pytest.param(12.0, id="float"),
            pytest.param(False, id="bool-false"),
            pytest.param([], id="empty-list"),
            pytest.param(["AAA"], id="list"),
            pytest.param({}, id="empty-dict"),
            pytest.param({"abbr": "AAA"}, id="dict"),
        ],
    )
    def test_non_text_cell_skips_the_row(self, column: str, cell: object) -> None:
        row = build_index_row(length=31, **{column: cell})
        assert parse_active_player(row) is None

    def test_supplied_slug_keeps_a_name_that_cannot_be_slugged(self) -> None:
        assert_parses_to(
            build_index_row(name="\u738b \u4f1f", slug="wang-wei"),
            build_expected_player(name="\u738b \u4f1f", slug="wang-wei"),
        )

    @pytest.mark.parametrize(
        ("cell", "text"),
        [
            pytest.param(None, "", id="none"),
            pytest.param(" \t\xa0 ", "", id="whitespace"),
            pytest.param("  new\xa0 york ", "new york", id="padded-case-kept"),
        ],
    )
    def test_team_and_position_cells_are_cleaned(
        self, cell: str | None, text: str
    ) -> None:
        assert_parses_to(build_index_row(team=cell), build_expected_player(team=text))
        assert_parses_to(
            build_index_row(position=cell), build_expected_player(position=text)
        )

    @pytest.mark.parametrize(
        ("length", "cell", "nationality"),
        [
            pytest.param(7, "CAN", None, id="length-7-has-no-cell"),
            pytest.param(8, "CAN", "CAN", id="length-8-reads-index-7"),
            pytest.param(8, "  can\xa0ada ", "can ada", id="padded-case-kept"),
            pytest.param(8, None, None, id="none"),
            pytest.param(8, "", None, id="empty"),
            pytest.param(8, " \t\xa0 ", None, id="whitespace"),
        ],
    )
    def test_nationality_cell(
        self, length: int, cell: object, nationality: str | None
    ) -> None:
        assert_parses_to(
            build_index_row(length=length, nationality=cell),
            build_expected_player(nationality=nationality),
        )

    @pytest.mark.parametrize(
        ("length", "cell", "birth_date"),
        [
            pytest.param(30, "97-1-13", None, id="length-30-has-no-cell"),
            pytest.param(31, "97-1-13", "1997-01-13", id="length-31-reads-index-30"),
            pytest.param(40, "97-1-13", "1997-01-13", id="extra-cells-ignored"),
            pytest.param(31, "30-1-1", "1930-01-01", id="pivot-30-is-1930"),
            pytest.param(31, "29-12-31", "2029-12-31", id="pivot-29-is-2029"),
            pytest.param(31, "00-2-29", "2000-02-29", id="leap-day-2000"),
            pytest.param(31, "\xa097-01-13\n", "1997-01-13", id="padded"),
            pytest.param(
                31,
                "\u0669\u0667-\u0661-\u0661\u0663",
                "1997-01-13",
                id="non-ascii-digits",
            ),
            pytest.param(31, "29-2-29", None, id="not-a-leap-year"),
            pytest.param(31, "97-13-1", None, id="month-13"),
            pytest.param(31, "97-1-0", None, id="day-0"),
            pytest.param(31, "1997-01-13", None, id="four-digit-year"),
            pytest.param(31, "7-1-13", None, id="one-digit-year"),
            pytest.param(31, "97-001-1", None, id="three-digit-month"),
            pytest.param(31, "97/1/13", None, id="slashes"),
            pytest.param(31, "97-1-13T00:00", None, id="time-suffix"),
            pytest.param(31, None, None, id="none"),
            pytest.param(31, "", None, id="empty"),
        ],
    )
    def test_birth_date_cell(
        self, length: int, cell: object, birth_date: str | None
    ) -> None:
        assert_parses_to(
            build_index_row(length=length, birth_date=cell),
            build_expected_player(birth_date=birth_date),
        )

    def test_supplied_unknown_slug_is_accepted(self) -> None:
        assert_parses_to(
            build_index_row(name="\u674e", slug="unknown"),
            build_expected_player(name="\u674e", slug="unknown"),
        )

    def test_unread_cells_are_not_type_checked(self) -> None:
        row = build_index_row(length=31)
        row[4] = 12.5
        row[29] = {"abbr": "AAA"}
        assert_parses_to(row, build_expected_player())

    def test_minimum_rows_counts_only_parsed_rows_and_keeps_duplicates(self) -> None:
        rows = [
            build_index_row(name="Zed Last", slug="zed-last"),
            build_index_row(length=3),
            build_index_row(name=None),
            build_index_row(),
            build_index_row(),
        ]
        assert parse_active_players(iter(rows), minimum_rows=3) == (
            build_expected_player(name="Zed Last", slug="zed-last"),
            build_expected_player(),
            build_expected_player(),
        )
        with pytest.raises(RowCountViolation) as failure:
            parse_active_players(iter(rows), minimum_rows=4)
        assert (failure.value.actual, failure.value.minimum) == (3, 4)


def build_season_row(**cells: object) -> dict[str, object]:
    return {"season": "2020-21", "capHit": "$1"} | cells


def build_expected_season(row: dict[str, object]) -> ContractSeason:
    return ContractSeason(
        season_start_year=2020, cap_hit_cents=100, source_snapshot=json.dumps(row)
    )


def build_raw_contract(**cells: object) -> dict[str, object]:
    return {"details": [build_season_row()]} | cells


def build_expected_contract(raw: dict[str, object]) -> ParsedContract:
    return ParsedContract(
        contract_type=None,
        is_entry_level=False,
        total_value_cents=None,
        term_years=1,
        signed_on=None,
        signing_team=None,
        expiry_status=None,
        seasons=(build_expected_season(build_season_row()),),
        source_snapshot=json.dumps(raw),
    )


def describe_types(value: object) -> object:
    if isinstance(value, dict):
        return {key: describe_types(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return tuple(map(describe_types, value))
    return type(value)


def assert_exact(
    actual: ContractSeason | ParsedContract, expected: ContractSeason | ParsedContract
) -> None:
    assert actual == expected
    assert describe_types(asdict(actual)) == describe_types(asdict(expected))


def assert_season_parses_to(row: dict[str, object], **values: object) -> None:
    expected = replace(build_expected_season(row), **values)
    assert_exact(parse_mapping_season(row), expected)


def assert_contract_parses_to(raw: dict[str, object], **values: object) -> None:
    expected = replace(build_expected_contract(raw), **values)
    assert_exact(parse_mapping_contract(raw), expected)


def assert_raises_exactly(
    parse: Callable[[dict[str, object]], object],
    raw: dict[str, object],
    error_type: type[CapSpaceParseError],
    attributes: dict[str, object],
) -> None:
    with pytest.raises(error_type) as failure:
        parse(raw)
    assert type(failure.value) is error_type
    assert {name: getattr(failure.value, name) for name in attributes} == attributes


def bad_money(
    value: str, reason: MoneyFailure = MoneyFailure.MALFORMED
) -> tuple[type[CapSpaceParseError], dict[str, object]]:
    return MoneyParseError, {"value": value, "reason": reason}


def bad_season(value: str) -> tuple[type[CapSpaceParseError], dict[str, object]]:
    return SeasonParseError, {"value": value}


def bad_document(
    reason: DocumentFailure, source: str
) -> tuple[type[CapSpaceParseError], dict[str, object]]:
    return ContractDocumentError, {"reason": reason, "source": source}


MISSING_CAP_HIT = bad_document(DocumentFailure.MISSING_CAP_HIT, "2020-21")
BAD_TERM = bad_document(DocumentFailure.INVALID_SEASONS, "contract term")
BAD_SEASON_SET = bad_document(DocumentFailure.INVALID_SEASONS, "embedded JSON")
BAD_ROWS = bad_document(DocumentFailure.INVALID_PAYLOAD, "contract rows")


class TestMappingSeasonValues:
    """What a season row does today with aliases and odd parsed values."""

    def test_keys_keep_only_ascii_letters_in_any_case(self) -> None:
        row: dict[str, object] = {
            "SEASON": "2020-21",
            "Cap_Hit": "$2",
            "NHL Salary": "$3",
            "Signing-Bonus": "$4",
            "Perf. Bonus": "$5",
            "Minors Salary (2)": "$6",
            "CLAUSE": "NMC",
            "Owning Team": "AAA",
        }
        assert_season_parses_to(
            row,
            cap_hit_cents=200,
            base_salary_cents=300,
            signing_bonus_cents=400,
            performance_bonus_cents=500,
            minors_salary_cents=600,
            clause="NMC",
            owning_team="AAA",
        )

    def test_the_last_colliding_key_wins(self) -> None:
        assert_season_parses_to(build_season_row(cap_hit="$2"), cap_hit_cents=200)

    @pytest.mark.parametrize("percent_first", [False, True])
    @pytest.mark.parametrize(
        ("column", "field"),
        [
            pytest.param("Cap Hit", "cap_hit_cents", id="cap-hit"),
            pytest.param("NHL Salary", "base_salary_cents", id="salary"),
            pytest.param("Signing Bonus", "signing_bonus_cents", id="signing-bonus"),
            pytest.param("Perf Bonus", "performance_bonus_cents", id="perf-bonus"),
            pytest.param("Minors Salary", "minors_salary_cents", id="minors-salary"),
        ],
    )
    def test_a_percentage_column_leaves_money_alone(
        self, column: str, field: str, percent_first: bool
    ) -> None:
        money: tuple[str, object] = (column, "$2")
        share: tuple[str, object] = (f"{column} %", "6.1%")
        base: dict[str, object] = {"season": "2020-21"}
        if column != "Cap Hit":
            base["capHit"] = "$1"
        row = base | dict([share, money] if percent_first else [money, share])
        expected = replace(build_expected_season(row), **{field: 200})
        assert_exact(parse_mapping_season(row), expected)

    def test_a_percentage_is_not_a_cap_hit(self) -> None:
        assert_raises_exactly(
            parse_mapping_season,
            {"season": "2020-21", "Cap Hit %": "6"},
            *MISSING_CAP_HIT,
        )

    @pytest.mark.parametrize(
        ("cells", "values"),
        [
            pytest.param(
                {"baseSalary": "$3", "nhlSalary": "$2"},
                {"base_salary_cents": 200},
                id="nhl-salary-first",
            ),
            pytest.param(
                {"nhlSalary": None, "baseSalary": "$3"}, {}, id="none-nhl-salary"
            ),
            pytest.param(
                {"nhlSalary": None, "baseSalary": "slide"},
                {},
                id="slide-behind-none-nhl-salary",
            ),
            pytest.param(
                {"signingBonus": None, "signingBonuses": "$3"},
                {},
                id="none-signing-bonus",
            ),
            pytest.param(
                {"performanceBonus": None, "performanceBonuses": "$3"},
                {},
                id="none-performance-bonus",
            ),
            pytest.param(
                {"performanceBonuses": None, "perfBonus": "$3"},
                {},
                id="none-performance-bonuses",
            ),
            pytest.param(
                {"perfBonus": "", "perfBonuses": "$3"}, {}, id="empty-perf-bonus"
            ),
            pytest.param(
                {"perfBonuses": "$4", "perfBonus": "$3"},
                {"performance_bonus_cents": 300},
                id="perf-bonus-before-bonuses",
            ),
            pytest.param(
                {"perfBonuses": "$3"},
                {"performance_bonus_cents": 300},
                id="last-performance-alias",
            ),
            pytest.param({"team": "AAA"}, {"owning_team": "AAA"}, id="team-alias"),
            pytest.param({"owningTeam": None, "team": "AAA"}, {}, id="none-team"),
            pytest.param({"owningTeam": "", "team": "AAA"}, {}, id="empty-team"),
            pytest.param({"capHitCents": "5"}, {}, id="cap-hit-first"),
        ],
    )
    def test_a_present_key_hides_its_aliases(
        self, cells: dict[str, object], values: dict[str, object]
    ) -> None:
        assert_season_parses_to(build_season_row(**cells), **values)

    def test_cap_hit_cents_alias_is_read_as_dollars(self) -> None:
        assert_season_parses_to(
            {"season": "2020-21", "capHitCents": 500}, cap_hit_cents=50_000
        )

    @pytest.mark.parametrize(
        ("cells", "values"),
        [
            pytest.param(
                {"capHit": 8_700_000}, {"cap_hit_cents": 870_000_000}, id="int"
            ),
            pytest.param({"capHit": 1.005}, {"cap_hit_cents": 101}, id="float"),
            pytest.param({"capHit": 0}, {"cap_hit_cents": 0}, id="zero-is-present"),
            pytest.param({"nhlSalary": 0}, {"base_salary_cents": 0}, id="zero-salary"),
            pytest.param(
                {"clause": False, "team": {"abbr": "AAA"}},
                {"clause": "False", "owning_team": "{'abbr': 'AAA'}"},
                id="bool-clause-dict-team",
            ),
            pytest.param(
                {"clause": [], "owningTeam": 0},
                {"clause": "[]", "owning_team": "0"},
                id="list-clause-int-team",
            ),
        ],
    )
    def test_non_text_cells_are_converted(
        self, cells: dict[str, object], values: dict[str, object]
    ) -> None:
        assert_season_parses_to(build_season_row(**cells), **values)

    @pytest.mark.parametrize(
        "cells",
        [
            pytest.param({"nhlSalary": ["slide"]}, id="list-salary"),
            pytest.param({"nhlSalary": {"Slide": None}}, id="dict-salary-key"),
            pytest.param({"type": ["ELC Slide"]}, id="list-type"),
            pytest.param({"type": {"slide": False}}, id="dict-type-key"),
            pytest.param(
                {"nhlSalary": "garbage", "type": "SLIDE"}, id="salary-never-parsed"
            ),
        ],
    )
    def test_slide_is_found_in_any_salary_or_type_value(
        self, cells: dict[str, object]
    ) -> None:
        assert_season_parses_to(build_season_row(**cells), is_slide=True)

    @pytest.mark.parametrize(
        ("row", "failure"),
        [
            pytest.param(
                build_season_row(capHit=True), bad_money("True"), id="bool-cap-hit"
            ),
            pytest.param(
                build_season_row(capHit=[]), bad_money("[]"), id="list-cap-hit"
            ),
            pytest.param(
                build_season_row(capHit=float("nan")),
                bad_money("nan", MoneyFailure.NONFINITE),
                id="nan-cap-hit",
            ),
            pytest.param(
                build_season_row(capHit=-1),
                bad_money("-1", MoneyFailure.NEGATIVE),
                id="negative-cap-hit",
            ),
            pytest.param(
                build_season_row(nhlSalary=False),
                bad_money("False"),
                id="bool-salary",
            ),
            pytest.param(
                build_season_row(signingBonus={}),
                bad_money("{}"),
                id="dict-signing-bonus",
            ),
            pytest.param(
                build_season_row(performanceBonus=[1]),
                bad_money("[1]"),
                id="list-performance-bonus",
            ),
            pytest.param(
                build_season_row(minorsSalary=True),
                bad_money("True"),
                id="bool-minors-salary",
            ),
            pytest.param(
                build_season_row(season=2020), bad_season("2020"), id="int-season"
            ),
            pytest.param(
                build_season_row(season=["2020-21"]),
                bad_season("['2020-21']"),
                id="list-season",
            ),
            pytest.param({"capHit": "$1"}, bad_season("None"), id="no-season"),
            pytest.param(
                build_season_row(capHit=None, capHitCents="5"),
                MISSING_CAP_HIT,
                id="none-cap-hit-hides-alias",
            ),
            pytest.param(
                {"Season": "2020-21"},
                bad_document(DocumentFailure.MISSING_CAP_HIT, "None"),
                id="source-reads-raw-season-key",
            ),
            pytest.param(
                build_season_row(season="x", capHit="y"),
                bad_season("x"),
                id="season-before-cap-hit",
            ),
            pytest.param(
                build_season_row(nhlSalary="s", capHit=None),
                MISSING_CAP_HIT,
                id="missing-cap-hit-before-salary",
            ),
            pytest.param(
                build_season_row(nhlSalary="s", capHit="c"),
                bad_money("c"),
                id="cap-hit-before-salary",
            ),
            pytest.param(
                build_season_row(signingBonus="b", nhlSalary="s"),
                bad_money("s"),
                id="salary-before-signing-bonus",
            ),
            pytest.param(
                build_season_row(performanceBonus="p", signingBonus="b"),
                bad_money("b"),
                id="signing-before-performance-bonus",
            ),
            pytest.param(
                build_season_row(minorsSalary="m", performanceBonus="p"),
                bad_money("p"),
                id="performance-bonus-before-minors",
            ),
        ],
    )
    def test_bad_row_reports_the_first_failure(
        self,
        row: dict[str, object],
        failure: tuple[type[CapSpaceParseError], dict[str, object]],
    ) -> None:
        assert_raises_exactly(parse_mapping_season, row, *failure)

    def test_snapshot_is_the_raw_row_unchanged(self) -> None:
        row: dict[str, object] = {
            "extra": {"nested": [1, 1.5, None, True]},
            "Season": "2020\u201321",
            "capHit": "$9",
            "cap_hit": 1,
            "clause": "  NMC ",
        }
        assert parse_mapping_season(row).source_snapshot == (
            '{"extra": {"nested": [1, 1.5, null, true]}, "Season": "2020\\u201321", '
            '"capHit": "$9", "cap_hit": 1, "clause": "  NMC "}'
        )

    def test_rounding_applies_to_every_money_cell(self) -> None:
        row = build_season_row(
            capHit="0.005",
            nhlSalary="0.005",
            signingBonus="0.005",
            performanceBonus="0.005",
            minorsSalary="0.005",
        )
        season = parse_mapping_season(row, rounding=ROUND_HALF_EVEN)
        assert (
            season.cap_hit_cents,
            season.base_salary_cents,
            season.signing_bonus_cents,
            season.performance_bonus_cents,
            season.minors_salary_cents,
        ) == (0, 0, 0, 0, 0)


class TestMappingContractValues:
    """What a contract object does today with odd parsed values."""

    @pytest.mark.parametrize(
        ("cells", "term"),
        [
            pytest.param({"term": "3 "}, 3, id="padded-text"),
            pytest.param({"term": 8}, 8, id="not-checked-against-seasons"),
            pytest.param(
                {"term": None, "termYears": "", "seasonsCount": 4},
                4,
                id="blank-aliases-fall-through",
            ),
            pytest.param({"term": [], "termYears": {}}, 1, id="empty-uses-count"),
            pytest.param({"seasonsCount": 5, "termYears": 2}, 2, id="alias-order"),
        ],
    )
    def test_term_is_read_from_the_first_non_blank_alias(
        self, cells: dict[str, object], term: int
    ) -> None:
        assert_contract_parses_to(build_raw_contract(**cells), term_years=term)

    @pytest.mark.parametrize(
        "cells",
        [
            pytest.param({"term": 3.0}, id="float"),
            pytest.param({"term": True}, id="bool-true"),
            pytest.param({"term": False, "termYears": 3}, id="bool-false"),
            pytest.param({"term": 0, "termYears": 3}, id="zero-is-present"),
            pytest.param({"term": -1}, id="negative"),
            pytest.param({"term": "  ", "termYears": 3}, id="whitespace-is-present"),
            pytest.param({"term": "3 years"}, id="words"),
        ],
    )
    def test_unusable_term_is_rejected(self, cells: dict[str, object]) -> None:
        assert_raises_exactly(
            parse_mapping_contract, build_raw_contract(**cells), *BAD_TERM
        )

    @pytest.mark.parametrize(
        ("cells", "values"),
        [
            pytest.param(
                {"type": False, "contractType": "ELC"},
                {"contract_type": "False"},
                id="false-type-hides-alias",
            ),
            pytest.param(
                {"type": {"name": "ELC"}},
                {"contract_type": "{'name': 'ELC'}", "is_entry_level": True},
                id="dict-type",
            ),
            pytest.param(
                {"type": "Standard Contract, formerly Entry Level"},
                {
                    "contract_type": "Standard Contract, formerly Entr",
                    "is_entry_level": True,
                },
                id="type-cut-after-entry-check",
            ),
            pytest.param(
                {"signingDate": {"date": "2020-07-01"}},
                {"signed_on": date(2020, 7, 1)},
                id="dict-date",
            ),
            pytest.param(
                {"signingDate": ["7/1/2020"]},
                {"signed_on": date(2020, 7, 1)},
                id="list-date",
            ),
            pytest.param({"signingTeam": 0}, {"signing_team": "0"}, id="int-team"),
            pytest.param(
                {"signingTeam": "  ", "team": "AAA"}, {}, id="whitespace-hides-team"
            ),
            pytest.param(
                {"expiryStatus": ["UFA", "RFA"]},
                {"expiry_status": "RFA"},
                id="list-expiry-prefers-rfa",
            ),
            pytest.param(
                {"expiryStatus": False, "expiry": "UFA"},
                {},
                id="false-expiry-hides-alias",
            ),
            pytest.param(
                {"id": False, "contractId": "x"},
                {"external_id": "False"},
                id="false-id-hides-alias",
            ),
            pytest.param({"id": 12.0}, {"external_id": "12.0"}, id="float-id"),
            pytest.param(
                {"id": [], "contractId": 0},
                {"external_id": "0"},
                id="empty-id-falls-through",
            ),
            pytest.param({"id": "  ", "contractId": "x"}, {}, id="whitespace-id"),
            pytest.param(
                {"value": "-", "totalValue": 5}, {}, id="dash-value-hides-total"
            ),
            pytest.param(
                {"value": "", "totalValue": 5},
                {"total_value_cents": 500},
                id="empty-value-falls-through",
            ),
            pytest.param(
                {"details": [], "seasons": [build_season_row()]},
                {},
                id="empty-details-falls-through",
            ),
        ],
    )
    def test_odd_metadata_is_accepted(
        self, cells: dict[str, object], values: dict[str, object]
    ) -> None:
        assert_contract_parses_to(build_raw_contract(**cells), **values)

    @pytest.mark.parametrize(
        ("cells", "failure"),
        [
            pytest.param(
                {"value": False, "totalValue": 5},
                bad_money("False"),
                id="bool-value",
            ),
            pytest.param(
                {"signingDate": 20200701},
                (SigningDateParseError, {"value": "20200701"}),
                id="int-date",
            ),
            pytest.param(
                {"signingDate": False, "signed_on": "2020-07-01"},
                (SigningDateParseError, {"value": "False"}),
                id="bool-date",
            ),
            pytest.param({"details": "rows"}, BAD_ROWS, id="text-rows"),
            pytest.param({"details": False}, BAD_ROWS, id="bool-rows"),
            pytest.param({"details": []}, BAD_SEASON_SET, id="no-rows"),
            pytest.param(
                {"details": [build_season_row(capHit="c"), "row"]},
                BAD_ROWS,
                id="row-shapes-before-row-values",
            ),
            pytest.param(
                {
                    "details": [
                        build_season_row(capHit="c"),
                        build_season_row(season="x"),
                    ],
                },
                bad_money("c"),
                id="earlier-row-first",
            ),
            pytest.param(
                {
                    "details": [
                        build_season_row(),
                        build_season_row(nhlSalary="s"),
                    ],
                    "term": 0,
                },
                bad_money("s"),
                id="later-row-before-duplicate-and-term",
            ),
            pytest.param(
                {
                    "details": [
                        build_season_row(),
                        build_season_row(season="2020-2021"),
                    ],
                    "term": 0,
                    "value": "v",
                },
                BAD_SEASON_SET,
                id="duplicate-before-term",
            ),
            pytest.param(
                {"term": 0, "value": "v", "signingDate": "d"},
                BAD_TERM,
                id="term-before-value",
            ),
            pytest.param(
                {"signingDate": "d", "value": "v"},
                bad_money("v"),
                id="value-before-date",
            ),
            pytest.param(
                {"details": [build_season_row(capHit="", buyout=True)]},
                MISSING_CAP_HIT,
                id="non-dict-buyout-is-counted",
            ),
            pytest.param(
                {"details": [{"season": "2020-21", "Cap Hit": "TOLLED"}]},
                bad_money("TOLLED"),
                id="tolled-needs-exact-key",
            ),
        ],
    )
    def test_bad_contract_reports_the_first_failure(
        self,
        cells: dict[str, object],
        failure: tuple[type[CapSpaceParseError], dict[str, object]],
    ) -> None:
        assert_raises_exactly(
            parse_mapping_contract, build_raw_contract(**cells), *failure
        )

    def test_uncounted_rows_are_never_validated_and_order_is_kept(self) -> None:
        later = build_season_row(season="2021-22")
        zero = build_season_row(capHit=0, buyout={})
        raw: dict[str, object] = {
            "unknown": {"nested": [None, 1.5]},
            "details": [
                later,
                {"season": "x", "capHit": "tolled", "nhlSalary": "s"},
                {"season": None, "cap_hit": "Postponed"},
                {"capHit": None, "buyout": {}},
                {"season": "2022-23", "capHitCents": 5, "buyout": {}},
                zero,
            ],
        }
        assert_contract_parses_to(
            raw,
            term_years=2,
            seasons=(
                replace(build_expected_season(later), season_start_year=2021),
                replace(build_expected_season(zero), cap_hit_cents=0),
            ),
        )


class TestUncountedSeasonKeys:
    @pytest.mark.parametrize(
        "row",
        [
            pytest.param({"capHit": "$1", "cap_hit": "TOLLED"}, id="cap-hit-first"),
            pytest.param({"capHit": None, "cap_hit": "TOLLED"}, id="none-cap-hit"),
        ],
    )
    def test_a_present_cap_hit_hides_its_alias(self, row: dict[str, object]) -> None:
        assert is_uncounted_season(row) is False

    @pytest.mark.parametrize(
        ("raw", "years"),
        [
            pytest.param(
                {"details": [], "seasons": [{"season": "2021-22", "capHit": "tolled"}]},
                frozenset({2021}),
                id="empty-details-falls-through",
            ),
            pytest.param(
                {
                    "details": [{"season": "2020-21", "capHit": "tolled"}],
                    "seasons": [{"season": "2021-22", "capHit": "tolled"}],
                },
                frozenset({2020}),
                id="details-beats-seasons",
            ),
        ],
    )
    def test_seasons_is_the_fallback_for_details(
        self, raw: dict[str, object], years: frozenset[int]
    ) -> None:
        assert find_uncounted_season_years(raw) == years


def build_table_page(header: tuple[str, ...], row: tuple[str, ...]) -> str:
    table = "".join(
        "<tr>" + "".join(f"<td>{cell}</td>" for cell in cells) + "</tr>"
        for cells in (header, row)
    )
    return f"<article><div>Total Value: $1</div><table>{table}</table></article>"


class TestPercentageTableColumns:
    @pytest.mark.parametrize(
        ("header", "row"),
        [
            pytest.param(
                ("Season", "Cap Hit", "Cap Hit %"),
                ("2020-21", "$2", "6.1%"),
                id="percent-after",
            ),
            pytest.param(
                ("Season", "Cap Hit %", "Cap Hit"),
                ("2020-21", "6", "$2"),
                id="percent-before",
            ),
        ],
    )
    def test_the_cap_hit_column_is_stored(
        self, header: tuple[str, ...], row: tuple[str, ...]
    ) -> None:
        (contract,) = parse_capspace_page(build_table_page(header, row))

        assert [season.cap_hit_cents for season in contract.seasons] == [200]

    def test_a_percentage_only_table_is_rejected(self) -> None:
        page = build_table_page(("Season", "Cap Hit %"), ("2020-21", "6"))

        with pytest.raises(ContractDocumentError) as failure:
            parse_capspace_page(page)

        assert failure.value.reason is DocumentFailure.MISSING_CAP_HIT

    @pytest.mark.parametrize("column", ["% Cap Hit", "%Cap Hit", "Cap % Hit"])
    @pytest.mark.parametrize(
        "other_blocks",
        [
            pytest.param("", id="alone"),
            pytest.param(
                build_table_page(("Season", "Cap Hit"), ("2020-21", "$2")),
                id="beside-a-good-block",
            ),
        ],
    )
    def test_a_percent_sign_anywhere_rejects_the_page(
        self, column: str, other_blocks: str
    ) -> None:
        page = other_blocks + build_table_page(("Season", column), ("2020-21", "6"))

        with pytest.raises(ContractDocumentError) as failure:
            parse_capspace_page(page)

        assert failure.value.reason is DocumentFailure.MISSING_CAP_HIT
