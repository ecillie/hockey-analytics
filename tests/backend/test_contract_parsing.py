"""Contract boundary regressions and generated amount/season inputs."""

from dataclasses import astuple
from datetime import date
import json
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType

import pytest
from app.ingestor.pipeline.contracts.repository import http as profile_http
from app.ingestor.pipeline.contracts.domain import (
    AbsenceReason,
    ActivePlayer,
    Candidate,
    ContractsAbsent,
    ContractsFound,
    ProfileFailure,
    ProfileStatus,
)
from app.ingestor.pipeline.contracts.errors import (
    ActiveContractError,
    CapSpaceParseError,
    ContractDocumentError,
    MoneyParseError,
    ProfileSlugError,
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
    parse_capspace_page,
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
            pytest.param("\u674e", "\u674e", "unknown", id="single-word-non-ascii"),
            pytest.param("\u200b", "\u200b", "unknown", id="zero-width-space"),
            pytest.param(0, "0", "0-unknown", id="int-zero"),
            pytest.param(12.0, "12.0", "12-0-unknown", id="float"),
            pytest.param(False, "False", "false-unknown", id="bool-false"),
            pytest.param([], "[]", "unknown", id="empty-list"),
            pytest.param(["A", "B"], "['A', 'B']", "b-a", id="list"),
            pytest.param(
                {"first": "A"}, "{'first': 'A'}", "first-a", id="dict-stringified"
            ),
        ],
    )
    def test_name_cell_is_stringified_and_slugged(
        self, name: object, text: str, slug: str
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
            pytest.param(0, "0", id="int-zero"),
            pytest.param(12.0, "12.0", id="float"),
            pytest.param(False, "False", id="bool-false"),
            pytest.param([], "[]", id="empty-list"),
            pytest.param({}, "{}", id="empty-dict"),
        ],
    )
    def test_slug_cell_is_used_or_replaced(self, cell: object, slug: str) -> None:
        assert_parses_to(
            build_index_row(name="Jane Doe", slug=cell),
            build_expected_player(slug=slug),
        )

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
            pytest.param(0, "0", id="int-zero"),
            pytest.param(12.0, "12.0", id="float"),
            pytest.param(False, "False", id="bool-false"),
            pytest.param(["AAA"], "['AAA']", id="list"),
            pytest.param({"abbr": "AAA"}, "{'abbr': 'AAA'}", id="dict"),
        ],
    )
    def test_team_and_position_cells_are_stringified(
        self, cell: object, text: str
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
            pytest.param(8, 0, "0", id="int-zero"),
            pytest.param(8, 1.5, "1.5", id="float"),
            pytest.param(8, False, "False", id="bool-false"),
            pytest.param(8, ["CAN"], "['CAN']", id="list"),
            pytest.param(8, {}, "{}", id="empty-dict"),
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
            pytest.param(31, 970113, None, id="int"),
            pytest.param(31, 97.1, None, id="float"),
            pytest.param(31, True, None, id="bool"),
            pytest.param(31, ["97-1-13"], None, id="list"),
            pytest.param(31, {"date": "97-1-13"}, None, id="dict"),
        ],
    )
    def test_birth_date_cell(
        self, length: int, cell: object, birth_date: str | None
    ) -> None:
        assert_parses_to(
            build_index_row(length=length, birth_date=cell),
            build_expected_player(birth_date=birth_date),
        )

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
