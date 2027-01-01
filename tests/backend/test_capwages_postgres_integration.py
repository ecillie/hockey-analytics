"""Every row the CapWages snapshot writes, and every condition that picks one."""

from collections.abc import Generator, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from decimal import Decimal
import json

import pytest
from sqlalchemy import text

from app.ingestor import ingestion
from app.ingestor.pipeline.contracts.domain import (
    ActiveContractProfile,
    ActiveContractSnapshot,
    ActivePlayer,
    ContractSeason,
    ParsedContract,
)
from app.ingestor.pipeline.contracts.errors import ActiveSeasonCapError
from app.ingestor.pipeline.contracts.tests.fixtures import SavedResponse
from app.ingestor.pipeline.errors import MissingSourceSnapshotError
from app.ingestor.sources.capwages.persist import (
    load_capwages_summary,
    load_contract_inputs,
    open_active_repository,
)

pytestmark = pytest.mark.integration

SEEDED_AT = datetime(2000, 1, 1, tzinfo=UTC)
NEW_ROW = {"created_at": "run", "updated_at": "run"}
UPDATED_ROW = {"created_at": "seeded", "updated_at": "run"}
KEPT_ROW = {"created_at": "seeded", "updated_at": "seeded"}
TABLES = (
    "teams",
    "players",
    "player_external_ids",
    "contracts",
    "contract_seasons",
    "source_records",
)
# Seeded players keep ids above this; players a run creates are labelled by link.
SEEDED_PLAYER_IDS = 20000


# Reading stored rows.


def read_clock(engine):
    with engine.connect() as connection:
        return connection.execute(text("SELECT clock_timestamp()")).scalar_one()


def read_table(engine, statement):
    with engine.connect() as connection:
        return [dict(row) for row in connection.execute(text(statement)).mappings()]


def read_raw_rows(engine):
    return {
        table: read_table(engine, f"SELECT * FROM {table} ORDER BY id")
        for table in TABLES
    }


def read_season_table(engine):
    return read_table(engine, "SELECT * FROM seasons ORDER BY start_year")


def label_timestamps(row, started, finished):
    for column in ("created_at", "updated_at"):
        value = row[column]
        if value == SEEDED_AT:
            row[column] = "seeded"
        elif started <= value <= finished:
            row[column] = "run"
    return row


@dataclass(slots=True, kw_only=True, frozen=True)
class StoredRows:
    """Every written table keyed by natural links instead of surrogate ids."""

    teams: dict[str, dict[str, object]]
    players: dict[object, dict[str, object]]
    links: dict[tuple[str, str], dict[str, object]]
    contracts: dict[tuple[str | None, str | None], dict[str, object]]
    seasons: dict[tuple[str | None, str | None, int], dict[str, object]]
    records: list[dict[str, object]]


def read_stored_rows(engine, started):
    finished = read_clock(engine)
    codes = {
        row["id"]: row["code"]
        for row in read_table(engine, "SELECT id,code FROM data_sources")
    }
    raw = read_raw_rows(engine)
    abbreviations = {row["id"]: row["abbreviation"] for row in raw["teams"]}
    teams = {
        row["abbreviation"]: label_timestamps(row, started, finished)
        for row in raw["teams"]
    }
    for row in raw["teams"]:
        row.pop("id")

    player_labels = {}
    for row in raw["player_external_ids"]:
        if row["player_id"] <= SEEDED_PLAYER_IDS:
            player_labels.setdefault(row["player_id"], f"new:{row['external_id']}")
    players = {}
    for row in raw["players"]:
        player_id = row.pop("id")
        label = player_labels.get(player_id, player_id)
        players[label] = label_timestamps(row, started, finished)

    links = {}
    for row in raw["player_external_ids"]:
        row.pop("id")
        row["player_id"] = player_labels.get(row["player_id"], row["player_id"])
        row["source"] = codes[row.pop("source_id")]
        links[row["source"], row["external_id"]] = label_timestamps(
            row, started, finished
        )

    contracts = {}
    contract_keys = {}
    for row in raw["contracts"]:
        source_id = row.pop("source_id")
        row["source"] = None if source_id is None else codes[source_id]
        row["player_id"] = player_labels.get(row["player_id"], row["player_id"])
        row["signing_team"] = abbreviations.get(row.pop("signing_team_id"))
        key = (row["source"], row["external_id"])
        contract_keys[row.pop("id")] = key
        contracts[key] = label_timestamps(row, started, finished)

    seasons = {}
    for row in raw["contract_seasons"]:
        row.pop("id")
        row["owning_team"] = abbreviations.get(row.pop("owning_team_id"))
        key = (*contract_keys[row.pop("contract_id")], row["season_start_year"])
        seasons[key] = label_timestamps(row, started, finished)

    stored = StoredRows(
        teams=teams,
        players=players,
        links=links,
        contracts=contracts,
        seasons=seasons,
        records=raw["source_records"],
    )
    assert len(stored.players) == len(raw["players"])
    assert len(stored.links) == len(raw["player_external_ids"])
    assert len(stored.contracts) == len(raw["contracts"])
    assert len(stored.seasons) == len(raw["contract_seasons"])
    return stored


# Expected rows.


def team_row(abbreviation, *, name=None, city=None, nhl=None, franchise=None):
    return {
        "nhl_team_id": nhl,
        "nhl_franchise_id": franchise,
        "abbreviation": abbreviation,
        "name": abbreviation if name is None else name,
        "city": city,
        "active": True,
    }


def player_row(first, last, *, born=None, position=None, nation=None, shoots=None):
    return {
        "first_name": first,
        "last_name": last,
        "birth_date": born,
        "primary_position": position,
        "shoots_catches": shoots,
        "nationality": nation,
        "active": True,
        "roster_status": "UNKNOWN",
        "roster_status_updated_at": None,
    }


def link_row(player, external_id, name, *, slug=None, source="capwages"):
    return {
        "player_id": player,
        "source": source,
        "external_id": external_id,
        "source_slug": slug,
        "source_name": name,
    }


def contract_row(
    player,
    external_id,
    *,
    signing_team,
    start,
    end,
    term,
    average,
    kind=None,
    expiry=None,
    total=None,
    entry=False,
    payload=None,
    signed_on=None,
    source="capwages",
):
    return {
        "player_id": player,
        "signing_team": signing_team,
        "source": source,
        "external_id": external_id,
        "signed_on": signed_on,
        "start_season": start,
        "end_season": end,
        "term_years": term,
        "contract_type": kind,
        "expiry_status": expiry,
        "total_value_cents": total,
        "average_value_cents": average,
        "is_entry_level": entry,
        "source_payload": payload,
    }


def season_row(
    year,
    *,
    owning_team,
    cap_hit,
    percentage,
    slide=False,
    base=None,
    signing=None,
    performance=None,
    cash=None,
    clauses=None,
):
    return {
        "season_start_year": year,
        "owning_team": owning_team,
        "base_salary_cents": base,
        "signing_bonus_cents": signing,
        "performance_bonus_cents": performance,
        "total_cash_cents": cash,
        "cap_hit_cents": cap_hit,
        "cap_percentage": None if percentage is None else Decimal(percentage),
        "is_slide": slide,
        "clauses": {} if clauses is None else clauses,
    }


def clauses_of(clause=None, minors=None):
    return {"clause": clause, "minors_salary_cents": minors, "source": "capwages"}


def summary_of(*, players, contracts, seasons, created, failures=0):
    return {
        "players": players,
        "contracts": contracts,
        "contract_seasons": seasons,
        "profile_failures": failures,
        "records_read": players + contracts + seasons,
        "records_created": created,
        "records_updated": contracts + seasons - created,
        "records_skipped": failures,
        "reconciliation_policy": "retain_missing",
    }


# Incoming snapshot.


def active_player(name, slug, *, team="DET", position="C", nation=None, born=None):
    return ActivePlayer(
        name=name,
        slug=slug,
        team=team,
        position=position,
        nationality=nation,
        birth_date=born,
    )


def season(year, cap_hit, **details):
    return ContractSeason(season_start_year=year, cap_hit_cents=cap_hit, **details)


def contract(
    *seasons,
    kind=None,
    total=None,
    expiry=None,
    signing_team=None,
    payload=None,
    entry=False,
    term=None,
    signed_on=None,
):
    return ParsedContract(
        contract_type=kind,
        is_entry_level=entry,
        total_value_cents=total,
        term_years=len(seasons) if term is None else term,
        signed_on=signed_on,
        signing_team=signing_team,
        expiry_status=expiry,
        seasons=seasons,
        external_id="ignored-by-capwages",
        source_snapshot=None if payload is None else json.dumps(payload),
    )


def snapshot(*profiles, failed=()):
    return ActiveContractSnapshot(
        profiles=tuple(
            ActiveContractProfile(player=player, contracts=tuple(contracts))
            for player, *contracts in profiles
        ),
        failed_slugs=failed,
    )


def save(incoming):
    with open_active_repository() as repository:
        return repository.save_snapshot(incoming)


# Stored rows that exist before a run.


def add_team(
    connection,
    team_id,
    abbreviation,
    *,
    name=None,
    city=None,
    nhl=None,
    franchise=None,
):
    connection.execute(
        text(
            """INSERT INTO teams
                   (id,abbreviation,name,city,nhl_team_id,nhl_franchise_id,
                    created_at,updated_at)
               VALUES (:id,:abbreviation,:name,:city,:nhl,:franchise,:at,:at)"""
        ),
        {
            "id": team_id,
            "abbreviation": abbreviation,
            "name": abbreviation if name is None else name,
            "city": city,
            "nhl": nhl,
            "franchise": franchise,
            "at": SEEDED_AT,
        },
    )


def add_player(
    connection,
    player_id,
    first,
    last,
    *,
    born=None,
    position=None,
    nation=None,
    shoots=None,
):
    connection.execute(
        text(
            """INSERT INTO players
                   (id,first_name,last_name,birth_date,primary_position,
                    nationality,shoots_catches,created_at,updated_at)
               VALUES (:id,:first,:last,:born,:position,:nation,:shoots,:at,:at)"""
        ),
        {
            "id": player_id,
            "first": first,
            "last": last,
            "born": born,
            "position": position,
            "nation": nation,
            "shoots": shoots,
            "at": SEEDED_AT,
        },
    )


def add_link(
    connection, player_id, external_id, *, source="capwages", slug=None, name=None
):
    connection.execute(
        text(
            """INSERT INTO player_external_ids
                   (player_id,source_id,external_id,source_slug,source_name,
                    created_at,updated_at)
               SELECT :player_id,id,:external_id,:slug,:name,:at,:at
                 FROM data_sources WHERE code=:source"""
        ),
        {
            "player_id": player_id,
            "external_id": external_id,
            "source": source,
            "slug": slug,
            "name": name,
            "at": SEEDED_AT,
        },
    )


def add_contract(
    connection,
    player_id,
    external_id,
    *,
    source="capwages",
    signing_team_id=None,
    signed_on=None,
    start=2009,
    end=2010,
    term=2,
    kind=None,
    expiry=None,
    total=None,
    average=None,
    entry=False,
    payload=None,
):
    """Insert a stored contract; ``source=None`` leaves it without a source."""
    return connection.execute(
        text(
            """INSERT INTO contracts
                   (player_id,signing_team_id,source_id,external_id,signed_on,
                    start_season,end_season,term_years,contract_type,
                    expiry_status,total_value_cents,average_value_cents,
                    is_entry_level,source_payload,created_at,updated_at)
               VALUES (:player_id,:signing_team_id,
                       (SELECT id FROM data_sources WHERE code=:source),
                       :external_id,:signed_on,:start,:end,:term,:kind,:expiry,
                       :total,:average,:entry,CAST(:payload AS jsonb),:at,:at)
            RETURNING id"""
        ),
        {
            "player_id": player_id,
            "signing_team_id": signing_team_id,
            "source": source,
            "external_id": external_id,
            "signed_on": signed_on,
            "start": start,
            "end": end,
            "term": term,
            "kind": kind,
            "expiry": expiry,
            "total": total,
            "average": average,
            "entry": entry,
            "payload": json.dumps({} if payload is None else payload),
            "at": SEEDED_AT,
        },
    ).scalar_one()


def add_season(connection, contract_id, stored):
    """Insert a stored season row described by ``season_row``."""
    connection.execute(
        text(
            """INSERT INTO contract_seasons
                   (contract_id,season_start_year,owning_team_id,
                    base_salary_cents,signing_bonus_cents,
                    performance_bonus_cents,total_cash_cents,cap_hit_cents,
                    cap_percentage,is_slide,clauses,created_at,updated_at)
               VALUES (:contract_id,:season_start_year,
                       (SELECT id FROM teams WHERE abbreviation=:owning_team),
                       :base_salary_cents,:signing_bonus_cents,
                       :performance_bonus_cents,:total_cash_cents,:cap_hit_cents,
                       :cap_percentage,:is_slide,CAST(:stored_clauses AS jsonb),
                       :at,:at)"""
        ),
        stored
        | {
            "contract_id": contract_id,
            "stored_clauses": json.dumps(stored["clauses"]),
            "at": SEEDED_AT,
        },
    )


@pytest.fixture
def season_table(database) -> Generator[list[dict[str, object]]]:
    """The migrated seasons, restored after a test adds or edits one."""
    before = read_season_table(database)
    try:
        yield before
    finally:
        with database.begin() as connection:
            connection.execute(text("TRUNCATE contracts CASCADE"))
            connection.execute(
                text("DELETE FROM seasons WHERE start_year<>ALL(:years)"),
                {"years": [row["start_year"] for row in before]},
            )
            connection.execute(
                text(
                    """UPDATE seasons SET salary_cap_cents=:salary_cap_cents,
                              updated_at=:updated_at
                        WHERE start_year=:start_year"""
                ),
                before,
            )


# A fresh snapshot: every inserted column.

FIRST_ID = "ann-alpha:2009:2010:0"
SECOND_ID = "ann-alpha:2040:2040:1"
THIRD_ID = "ann-alpha:2011:2011:2"
FOURTH_ID = "bo-beta:2012:2012:0"
FIFTH_ID = "bo-beta:2008:2008:1"
FRESH_PAYLOAD = {"type": "Entry Level", "details": [{"season": "2010-11"}]}
# The first contract lists 2010 before 2009: the average is the first one listed.
ANN = (
    active_player(
        "Ann Alpha", "ann-alpha", position="L", nation="swe", born="1995-03-04"
    ),
    contract(
        season(
            2010,
            90000000,
            is_slide=True,
            base_salary_cents=1,
            signing_bonus_cents=2,
            performance_bonus_cents=3,
            minors_salary_cents=4,
            clause="NTC",
            owning_team="NYR",
        ),
        season(2009, 80000000),
        kind="Entry Level",
        total=170000000,
        expiry="RFA",
        signing_team="bos",
        payload=FRESH_PAYLOAD,
        term=7,
        signed_on=date(2009, 7, 1),
    ),
    contract(season(2040, 60000000), entry=True),
    contract(
        season(2011, 70000000),
        kind="Two-way elc",
        total=0,
        expiry="UFA",
        signing_team="Anaheim Ducks",
        payload={},
    ),
)
BO = (
    active_player("Bo Beta", "bo-beta", team="det", position="X"),
    contract(season(2012, 65000000), kind="Standard", entry=True),
    contract(season(2008, 50000000), signing_team=""),
)
CY = (active_player("Cy Gamma", "cy-gamma", team="TOT", position="R"),)
FRESH_SNAPSHOT = snapshot(ANN, BO, CY, failed=("cy-gamma",))

FRESH_TEAMS = {"BOS": team_row("BOS"), "DET": team_row("DET")}
FRESH_PLAYERS = {
    "new:ann-alpha": player_row(
        "Ann", "Alpha", born=date(1995, 3, 4), position="LW", nation="SWE"
    ),
    "new:bo-beta": player_row("Bo", "Beta"),
    "new:cy-gamma": player_row("Cy", "Gamma", position="RW"),
}
FRESH_LINKS = {
    ("capwages", slug): link_row(f"new:{slug}", slug, name, slug=slug)
    for slug, name in (
        ("ann-alpha", "Ann Alpha"),
        ("bo-beta", "Bo Beta"),
        ("cy-gamma", "Cy Gamma"),
    )
}
FRESH_CONTRACTS = {
    ("capwages", FIRST_ID): contract_row(
        "new:ann-alpha",
        FIRST_ID,
        signing_team="BOS",
        start=2009,
        end=2010,
        term=2,
        average=90000000,
        kind="Entry Level",
        expiry="RFA",
        total=170000000,
        entry=True,
        payload=FRESH_PAYLOAD,
        signed_on=date(2009, 7, 1),
    ),
    # A contract without a source snapshot stores JSON null, not an empty object.
    ("capwages", SECOND_ID): contract_row(
        "new:ann-alpha",
        SECOND_ID,
        signing_team="DET",
        start=2040,
        end=2040,
        term=1,
        average=60000000,
    ),
    ("capwages", THIRD_ID): contract_row(
        "new:ann-alpha",
        THIRD_ID,
        signing_team=None,
        start=2011,
        end=2011,
        term=1,
        average=70000000,
        kind="Two-way elc",
        expiry="UFA",
        total=0,
        entry=True,
        payload={},
    ),
    # The signing team is upper-cased but the player's own team is not, so a
    # lower-case team signs a contract whose seasons have no owning team.
    ("capwages", FOURTH_ID): contract_row(
        "new:bo-beta",
        FOURTH_ID,
        signing_team="DET",
        start=2012,
        end=2012,
        term=1,
        average=65000000,
        kind="Standard",
    ),
    ("capwages", FIFTH_ID): contract_row(
        "new:bo-beta",
        FIFTH_ID,
        signing_team=None,
        start=2008,
        end=2008,
        term=1,
        average=50000000,
    ),
}
# Total cash is base salary plus signing bonus, without the performance bonus.
FRESH_SEASONS = {
    ("capwages", FIRST_ID, 2010): season_row(
        2010,
        owning_team="DET",
        cap_hit=90000000,
        percentage="0.01515152",
        slide=True,
        base=1,
        signing=2,
        performance=3,
        cash=3,
        clauses=clauses_of("NTC", 4),
    ),
    ("capwages", FIRST_ID, 2009): season_row(
        2009,
        owning_team="DET",
        cap_hit=80000000,
        percentage="0.01408451",
        clauses=clauses_of(),
    ),
    ("capwages", SECOND_ID, 2040): season_row(
        2040, owning_team="DET", cap_hit=60000000, percentage=None, clauses=clauses_of()
    ),
    ("capwages", THIRD_ID, 2011): season_row(
        2011,
        owning_team="DET",
        cap_hit=70000000,
        percentage="0.01088647",
        clauses=clauses_of(),
    ),
    ("capwages", FOURTH_ID, 2012): season_row(
        2012,
        owning_team=None,
        cap_hit=65000000,
        percentage="0.00925926",
        clauses=clauses_of(),
    ),
    ("capwages", FIFTH_ID, 2008): season_row(
        2008,
        owning_team=None,
        cap_hit=50000000,
        percentage="0.00881834",
        clauses=clauses_of(),
    ),
}


def stamped(rows, times):
    return {key: row | times for key, row in rows.items()}


class TestFreshSnapshotWritesEveryColumn:
    def test_rows_and_summary_match_the_snapshot(self, season_table, database):
        started = read_clock(database)

        summary = save(FRESH_SNAPSHOT)

        assert summary == summary_of(
            players=3, contracts=5, seasons=6, created=11, failures=1
        )
        stored = read_stored_rows(database, started)
        assert stored.teams == stamped(FRESH_TEAMS, NEW_ROW)
        assert stored.players == stamped(FRESH_PLAYERS, NEW_ROW)
        assert stored.links == stamped(FRESH_LINKS, NEW_ROW)
        assert stored.contracts == stamped(FRESH_CONTRACTS, NEW_ROW)
        assert stored.seasons == stamped(FRESH_SEASONS, NEW_ROW)
        assert stored.records == []

    def test_only_the_missing_season_is_added(self, season_table, database):
        save(FRESH_SNAPSHOT)

        after = read_season_table(database)

        added = [row for row in after if row["start_year"] == 2040]
        assert [row for row in after if row["start_year"] != 2040] == season_table
        assert len(added) == 1
        assert {
            key: value
            for key, value in added[0].items()
            if key not in ("created_at", "updated_at")
        } == {
            "start_year": 2040,
            "end_year": 2041,
            "label": "2040-41",
            "regular_start_date": None,
            "regular_end_date": None,
            "salary_cap_cents": None,
        }

    def test_stored_json_null_is_not_an_empty_object(self, season_table, database):
        save(FRESH_SNAPSHOT)

        types = read_table(
            database,
            "SELECT external_id, jsonb_typeof(source_payload) AS kind FROM contracts",
        )

        assert {row["external_id"]: row["kind"] for row in types} == {
            FIRST_ID: "object",
            SECOND_ID: "null",
            THIRD_ID: "object",
            FOURTH_ID: "null",
            FIFTH_ID: "null",
        }


# The second identical run.

BUMPED_ON_RERUN = {
    "teams": True,
    # The second run finds each player by name, so only the link is written.
    "players": False,
    "player_external_ids": True,
    # No value differs on an identical run, so the last-updated time stays.
    "contracts": False,
    "contract_seasons": False,
    "source_records": False,
}


def drop_update_times(rows):
    return [
        {column: value for column, value in row.items() if column != "updated_at"}
        for row in rows
    ]


class TestSecondIdenticalRun:
    @pytest.fixture
    def applied_rows(self, season_table, database):
        save(FRESH_SNAPSHOT)
        return read_raw_rows(database)

    def test_rows_keep_every_value_and_contract_update_times(
        self, applied_rows, database
    ):
        summary = save(FRESH_SNAPSHOT)

        assert summary == summary_of(
            players=3, contracts=5, seasons=6, created=0, failures=1
        )
        after = read_raw_rows(database)
        for table in TABLES:
            assert drop_update_times(after[table]) == drop_update_times(
                applied_rows[table]
            ), table
        for table, bumped in BUMPED_ON_RERUN.items():
            advanced = [
                now.get("updated_at") != before.get("updated_at")
                for now, before in zip(after[table], applied_rows[table], strict=True)
            ]
            assert advanced == [bumped] * len(applied_rows[table]), table


# The last-updated time moves exactly when a stored value changes.

FIRST_CONTRACT_ROW = f"contracts WHERE external_id='{FIRST_ID}'"
FIRST_SEASON_ROW = f"""contract_seasons WHERE season_start_year=2010 AND contract_id=(
    SELECT id FROM contracts WHERE external_id='{FIRST_ID}')"""
STALE_VALUES = [
    *(
        pytest.param("contracts", FIRST_CONTRACT_ROW, assignment, id=assignment)
        for assignment in (
            "player_id=(SELECT max(id) FROM players)",
            "signing_team_id=NULL",
            "start_season=2008",
            "end_season=2012",
            "term_years=9",
            "contract_type=NULL",
            "expiry_status=NULL",
            "total_value_cents=NULL",
            "average_value_cents=1",
            "is_entry_level=false",
            "source_payload='{}'::jsonb",
            "signed_on=NULL",
        )
    ),
    *(
        pytest.param("contract_seasons", FIRST_SEASON_ROW, assignment, id=assignment)
        for assignment in (
            "owning_team_id=NULL",
            "cap_hit_cents=1",
            "cap_percentage=NULL",
            "is_slide=false",
            "base_salary_cents=NULL",
            "signing_bonus_cents=9",
            "performance_bonus_cents=NULL",
            "total_cash_cents=NULL",
            "clauses='{}'::jsonb",
        )
    ),
]


class TestRerunMovesOnlyTheChangedRowsUpdateTime:
    @pytest.mark.parametrize(("table", "target", "assignment"), STALE_VALUES)
    def test_one_stale_value_moves_one_row(
        self, season_table, database, table, target, assignment
    ):
        save(FRESH_SNAPSHOT)
        applied = read_raw_rows(database)
        with database.begin() as connection:
            stale = connection.execute(
                text(
                    f"UPDATE {table} SET {assignment} WHERE id=(SELECT id FROM {target}) RETURNING id"
                )
            ).scalar_one()

        save(FRESH_SNAPSHOT)

        after = read_raw_rows(database)
        for name in ("contracts", "contract_seasons"):
            assert drop_update_times(after[name]) == drop_update_times(applied[name])
            assert [
                row["id"]
                for row, before in zip(after[name], applied[name], strict=True)
                if row["updated_at"] > before["updated_at"]
            ] == ([stale] if name == table else [])


# Updating a stored contract and its seasons.


class TestUpdateFillsEveryEmptyColumn:
    @pytest.fixture
    def empty_rows(self, database):
        """The stored contract belongs to another player and has nothing filled."""
        with database.begin() as connection:
            add_team(connection, 901, "BOS")
            add_team(connection, 902, "DET")
            add_player(connection, 20001, "Ann", "Alpha")
            add_player(connection, 20009, "Wrong", "Owner")
            contract_id = add_contract(
                connection, 20009, FIRST_ID, start=2005, end=2006, term=9
            )
            add_season(
                connection,
                contract_id,
                season_row(2009, owning_team=None, cap_hit=1, percentage=None),
            )
            add_season(
                connection,
                contract_id,
                season_row(2012, owning_team=None, cap_hit=2, percentage=None),
            )

    def test_stored_nulls_take_the_snapshot_values(self, empty_rows, database):
        started = read_clock(database)

        summary = save(
            snapshot(
                (
                    active_player("Ann Alpha", "ann-alpha"),
                    contract(
                        season(2009, 80000000, is_slide=True),
                        season(
                            2010,
                            90000000,
                            base_salary_cents=70,
                            signing_bonus_cents=5,
                            clause="NMC",
                        ),
                        kind="ELC",
                        total=170000000,
                        expiry="RFA",
                        signing_team="BOS",
                        payload=FRESH_PAYLOAD,
                        signed_on=date(2009, 7, 1),
                    ),
                )
            )
        )

        assert summary == summary_of(players=1, contracts=1, seasons=2, created=1)
        stored = read_stored_rows(database, started)
        assert stored.contracts == {
            ("capwages", FIRST_ID): contract_row(
                20001,
                FIRST_ID,
                signing_team="BOS",
                start=2009,
                end=2010,
                term=2,
                average=80000000,
                kind="ELC",
                expiry="RFA",
                total=170000000,
                entry=True,
                payload=FRESH_PAYLOAD,
                signed_on=date(2009, 7, 1),
            )
            | UPDATED_ROW
        }
        assert stored.seasons == {
            ("capwages", FIRST_ID, 2009): season_row(
                2009,
                owning_team="DET",
                cap_hit=80000000,
                percentage="0.01408451",
                slide=True,
                clauses=clauses_of(),
            )
            | UPDATED_ROW,
            ("capwages", FIRST_ID, 2010): season_row(
                2010,
                owning_team="DET",
                cap_hit=90000000,
                percentage="0.01515152",
                base=70,
                signing=5,
                cash=75,
                clauses=clauses_of("NMC"),
            )
            | NEW_ROW,
            # A stored season the snapshot no longer lists is retained.
            ("capwages", FIRST_ID, 2012): season_row(
                2012, owning_team=None, cap_hit=2, percentage=None
            )
            | KEPT_ROW,
        }


FILLED_SEASON = season_row(
    2009,
    owning_team="DET",
    cap_hit=80000000,
    percentage="0.50000000",
    slide=True,
    base=1,
    signing=2,
    performance=3,
    cash=4,
    clauses={"kept": True},
)


class TestUpdateKeepsTheStoredValuesTheRunLacks:
    @pytest.fixture
    def filled_rows(self, season_table, database):
        with database.begin() as connection:
            connection.execute(
                text("UPDATE seasons SET salary_cap_cents=NULL WHERE start_year=2009")
            )
            add_team(connection, 901, "BOS")
            add_team(connection, 902, "DET")
            add_player(connection, 20001, "Ann", "Alpha")
            contract_id = add_contract(
                connection,
                20001,
                "ann-alpha:2009:2009:0",
                signing_team_id=901,
                signed_on=date(2001, 2, 3),
                start=2005,
                end=2006,
                term=9,
                kind="ELC",
                expiry="UFA",
                total=5,
                average=6,
                entry=True,
                payload={"old": True},
            )
            add_season(connection, contract_id, FILLED_SEASON)

    def test_omitted_values_stay_and_the_rest_take_the_snapshot(
        self, filled_rows, database
    ):
        started = read_clock(database)

        summary = save(
            snapshot(
                (
                    active_player("Ann Alpha", "ann-alpha", team="ALL"),
                    contract(season(2009, 70000000)),
                )
            )
        )

        assert summary == summary_of(players=1, contracts=1, seasons=1, created=0)
        stored = read_stored_rows(database, started)
        assert stored.contracts == {
            ("capwages", "ann-alpha:2009:2009:0"): contract_row(
                20001,
                "ann-alpha:2009:2009:0",
                signing_team="BOS",
                start=2009,
                end=2009,
                term=1,
                average=70000000,
                kind="ELC",
                expiry="UFA",
                total=5,
                entry=True,
                signed_on=date(2001, 2, 3),
            )
            | UPDATED_ROW
        }
        assert stored.seasons == {
            ("capwages", "ann-alpha:2009:2009:0", 2009): FILLED_SEASON
            | {
                "cap_hit_cents": 70000000,
                "is_slide": False,
                "clauses": {"kept": True} | clauses_of(),
            }
            | UPDATED_ROW
        }


# Salary, bonus, clause and signing date values the page only partly gives.

STORED_PAY = season_row(
    2009,
    owning_team="DET",
    cap_hit=80000000,
    percentage="0.01408451",
    base=100,
    signing=20,
    performance=3,
    cash=120,
    clauses=clauses_of("NMC", 7),
)


@dataclass(slots=True, kw_only=True, frozen=True)
class PartialPayCase:
    incoming: Mapping[str, object]
    changed: Mapping[str, object]


PARTIAL_PAY_CASES = [
    pytest.param(PartialPayCase(incoming={}, changed={}), id="nothing-given"),
    pytest.param(
        PartialPayCase(
            incoming={"base_salary_cents": 200},
            changed={"base_salary_cents": 200, "total_cash_cents": 220},
        ),
        id="base-only",
    ),
    pytest.param(
        PartialPayCase(
            incoming={"signing_bonus_cents": 0},
            changed={"signing_bonus_cents": 0, "total_cash_cents": 100},
        ),
        id="zero-signing-bonus-only",
    ),
    pytest.param(
        PartialPayCase(
            incoming={"performance_bonus_cents": 4},
            changed={"performance_bonus_cents": 4},
        ),
        id="performance-bonus-only",
    ),
    pytest.param(
        PartialPayCase(
            incoming={"clause": "M-NTC"},
            changed={"clauses": clauses_of("M-NTC", 7)},
        ),
        id="clause-only",
    ),
    pytest.param(
        PartialPayCase(
            incoming={"minors_salary_cents": 8},
            changed={"clauses": clauses_of("NMC", 8)},
        ),
        id="minors-salary-only",
    ),
]


class TestPartialPayKeepsTheMissingValues:
    @pytest.fixture(params=PARTIAL_PAY_CASES)
    def case(self, request, database):
        with database.begin() as connection:
            add_team(connection, 902, "DET")
            add_player(connection, 20001, "Ann", "Alpha")
            contract_id = add_contract(
                connection,
                20001,
                "ann-alpha:2009:2009:0",
                signing_team_id=902,
                signed_on=date(2009, 7, 1),
                start=2009,
                end=2009,
                term=1,
                average=80000000,
            )
            add_season(connection, contract_id, STORED_PAY)
        return request.param

    def test_given_values_replace_and_missing_values_stay(self, case, database):
        started = read_clock(database)

        save(
            snapshot(
                (
                    active_player("Ann Alpha", "ann-alpha"),
                    contract(season(2009, 80000000, **case.incoming)),
                )
            )
        )

        stored = read_stored_rows(database, started)
        key = ("capwages", "ann-alpha:2009:2009:0")
        assert stored.contracts[key]["signed_on"] == date(2009, 7, 1)
        times = UPDATED_ROW if case.changed else KEPT_ROW
        assert stored.seasons == {(*key, 2009): STORED_PAY | case.changed | times}


EMPTY_CLAUSES_CASES = [
    pytest.param({"clause": "NTC"}, clauses_of("NTC"), id="clause-only"),
    pytest.param({"minors_salary_cents": 8}, clauses_of(minors=8), id="minors-only"),
    pytest.param({}, clauses_of(), id="neither"),
]


def add_pay_contract(connection, stored_season, *, signed_on):
    """Store the one-season contract that the pay tests save over."""
    add_team(connection, 902, "DET")
    add_player(connection, 20001, "Ann", "Alpha")
    contract_id = add_contract(
        connection,
        20001,
        "ann-alpha:2009:2009:0",
        signing_team_id=902,
        signed_on=signed_on,
        start=2009,
        end=2009,
        term=1,
        average=80000000,
    )
    add_season(connection, contract_id, stored_season)


class TestStoredEmptyClausesTakeEveryKey:
    @pytest.mark.parametrize(("incoming", "clauses"), EMPTY_CLAUSES_CASES)
    def test_keys_are_filled_once(self, database, incoming, clauses):
        stored_season = STORED_PAY | {"clauses": {}}
        with database.begin() as connection:
            add_pay_contract(connection, stored_season, signed_on=date(2009, 7, 1))
        page = snapshot(
            (
                active_player("Ann Alpha", "ann-alpha"),
                contract(season(2009, 80000000, **incoming)),
            )
        )
        started = read_clock(database)

        save(page)

        key = ("capwages", "ann-alpha:2009:2009:0", 2009)
        stored = read_stored_rows(database, started)
        assert stored.seasons == {
            key: stored_season | {"clauses": clauses} | UPDATED_ROW
        }
        filled = read_raw_rows(database)["contract_seasons"]

        save(page)

        assert read_raw_rows(database)["contract_seasons"] == filled


class TestPageWithoutClausesKeepsTheStoredSource:
    def test_row_is_unchanged(self, database):
        clauses = clauses_of("NMC", 7) | {"source": "capspace"}
        stored_season = STORED_PAY | {"clauses": clauses}
        with database.begin() as connection:
            add_pay_contract(connection, stored_season, signed_on=date(2009, 7, 1))
        before = read_raw_rows(database)["contract_seasons"]

        save(
            snapshot(
                (
                    active_player("Ann Alpha", "ann-alpha"),
                    contract(season(2009, 80000000)),
                )
            )
        )

        assert read_raw_rows(database)["contract_seasons"] == before


class TestNewerSigningDateReplacesTheStoredOne:
    def test_the_page_date_is_stored(self, database):
        with database.begin() as connection:
            add_pay_contract(connection, STORED_PAY, signed_on=date(2009, 7, 1))
        started = read_clock(database)

        save(
            snapshot(
                (
                    active_player("Ann Alpha", "ann-alpha"),
                    contract(season(2009, 80000000), signed_on=date(2010, 8, 2)),
                )
            )
        )

        stored = read_stored_rows(database, started)
        row = stored.contracts[("capwages", "ann-alpha:2009:2009:0")]
        assert row["signed_on"] == date(2010, 8, 2)
        assert row["updated_at"] == UPDATED_ROW["updated_at"]


# Values a later run does not give, saved over an earlier run.

RERUN_ID = "ann-alpha:2009:2009:0"


@dataclass(slots=True, kw_only=True, frozen=True)
class OneSeasonPage:
    """A one-contract, one-season profile that gives every value by default."""

    team: str = "DET"
    signing_team: str | None = "BOS"
    kind: str | None = "Entry Level"
    expiry: str | None = "RFA"
    total: int | None = 170000000
    cap_hit: int = 80000000

    def build_snapshot(self):
        return snapshot(
            (
                active_player("Ann Alpha", "ann-alpha", team=self.team),
                contract(
                    season(2009, self.cap_hit),
                    kind=self.kind,
                    total=self.total,
                    expiry=self.expiry,
                    signing_team=self.signing_team,
                ),
            )
        )


FULL_PAGE = OneSeasonPage()


def remove_salary_cap(engine):
    with engine.begin() as connection:
        connection.execute(
            text("UPDATE seasons SET salary_cap_cents=NULL WHERE start_year=2009")
        )


@dataclass(slots=True, kw_only=True, frozen=True)
class OmissionCase:
    page: OneSeasonPage = FULL_PAGE
    cap_removed: bool = False


# Without a signing team on the page, the player's own team is used, so a run has
# no signing team only when neither maps to a team.
OMISSION_CASES = [
    pytest.param(
        OmissionCase(page=replace(FULL_PAGE, kind=None)),
        id="contract-type-and-entry-flag",
    ),
    pytest.param(
        OmissionCase(page=replace(FULL_PAGE, expiry=None)), id="expiry-status"
    ),
    pytest.param(OmissionCase(page=replace(FULL_PAGE, total=None)), id="total-value"),
    pytest.param(
        OmissionCase(page=replace(FULL_PAGE, signing_team="Anaheim Ducks")),
        id="unmapped-signing-team",
    ),
    pytest.param(
        OmissionCase(page=replace(FULL_PAGE, signing_team=None, team="ALL")),
        id="no-signing-team-and-no-player-team",
    ),
    pytest.param(OmissionCase(page=replace(FULL_PAGE, team="ALL")), id="owning-team"),
    pytest.param(OmissionCase(cap_removed=True), id="cap-percentage"),
]


class TestRerunWithoutAValueLeavesTheRowsUnchanged:
    @pytest.mark.parametrize("case", OMISSION_CASES)
    def test_contract_and_season_rows_keep_values_and_update_times(
        self, season_table, database, case
    ):
        save(FULL_PAGE.build_snapshot())
        if case.cap_removed:
            remove_salary_cap(database)
        before = read_raw_rows(database)

        save(case.page.build_snapshot())

        after = read_raw_rows(database)
        assert after["contracts"] == before["contracts"]
        assert after["contract_seasons"] == before["contract_seasons"]


class TestRerunWithoutASigningTeamAfterATrade:
    def test_the_stored_signing_team_beats_the_players_current_team(self, database):
        save(FULL_PAGE.build_snapshot())
        started = read_clock(database)

        save(replace(FULL_PAGE, signing_team=None, team="NYR").build_snapshot())

        row = read_stored_rows(database, started).contracts["capwages", RERUN_ID]
        assert row["signing_team"] == "BOS"

    def test_an_empty_stored_signing_team_takes_the_players_current_team(
        self, database
    ):
        save(replace(FULL_PAGE, signing_team=None, team="ALL").build_snapshot())
        first = read_stored_rows(database, SEEDED_AT).contracts["capwages", RERUN_ID]
        assert first["signing_team"] is None
        started = read_clock(database)

        save(replace(FULL_PAGE, signing_team=None, team="DET").build_snapshot())

        row = read_stored_rows(database, started).contracts["capwages", RERUN_ID]
        assert (row["signing_team"], row["updated_at"]) == ("DET", "run")


class TestRerunAppliesNewValuesBesideOmittedOnes:
    def test_given_values_replace_while_omitted_ones_stay(self, database):
        save(FULL_PAGE.build_snapshot())
        started = read_clock(database)

        save(
            OneSeasonPage(
                team="ALL",
                signing_team="NYR",
                kind=None,
                expiry="UFA",
                total=90000000,
                cap_hit=90000000,
            ).build_snapshot()
        )

        stored = read_stored_rows(database, started)
        row = stored.contracts["capwages", RERUN_ID]
        assert (
            row["signing_team"],
            row["contract_type"],
            row["is_entry_level"],
            row["expiry_status"],
            row["total_value_cents"],
            row["updated_at"],
        ) == ("NYR", "Entry Level", True, "UFA", 90000000, "run")
        row = stored.seasons["capwages", RERUN_ID, 2009]
        assert (row["owning_team"], row["cap_percentage"], row["updated_at"]) == (
            "DET",
            Decimal("0.01584507"),
            "run",
        )


class TestRerunWithNewValuesReplacesTheStoredOnes:
    def test_every_new_value_is_stored_even_when_zero(self, database):
        save(FULL_PAGE.build_snapshot())
        started = read_clock(database)

        save(
            OneSeasonPage(
                team="NYR",
                signing_team="NYR",
                kind="Standard",
                expiry="UFA",
                total=0,
                cap_hit=0,
            ).build_snapshot()
        )

        stored = read_stored_rows(database, started)
        row = stored.contracts["capwages", RERUN_ID]
        assert (
            row["signing_team"],
            row["contract_type"],
            row["is_entry_level"],
            row["expiry_status"],
            row["total_value_cents"],
            row["updated_at"],
        ) == ("NYR", "Standard", False, "UFA", 0, "run")
        row = stored.seasons["capwages", RERUN_ID, 2009]
        assert (row["owning_team"], row["cap_percentage"], row["updated_at"]) == (
            "NYR",
            Decimal("0"),
            "run",
        )


class TestRerunWithoutATypeKeepsTheStoredEntryFlag:
    def test_a_flag_stored_without_a_type_stays_on(self, database):
        with database.begin() as connection:
            add_team(connection, 902, "DET")
            add_player(connection, 20001, "Ann", "Alpha")
            contract_id = add_contract(
                connection,
                20001,
                RERUN_ID,
                signing_team_id=902,
                start=2009,
                end=2009,
                term=1,
                average=80000000,
                entry=True,
            )
            add_season(connection, contract_id, STORED_PAY)

        save(replace(FULL_PAGE, kind=None).build_snapshot())

        rows = read_table(
            database, "SELECT contract_type,is_entry_level FROM contracts"
        )
        assert rows == [{"contract_type": None, "is_entry_level": True}]


# Contract term.


class TestContractWithAGapInItsSeasons:
    def test_term_counts_the_listed_seasons(self, database):
        save(
            snapshot(
                (
                    active_player("Ann Alpha", "ann-alpha"),
                    contract(season(2009, 80000000), season(2011, 90000000)),
                )
            )
        )

        rows = read_table(
            database,
            "SELECT external_id,start_season,end_season,term_years FROM contracts",
        )
        assert rows == [
            {
                "external_id": "ann-alpha:2009:2011:0",
                "start_season": 2009,
                "end_season": 2011,
                "term_years": 2,
            }
        ]


# Which stored contract an incoming one updates.

DECOY_SEASONS = tuple(
    season_row(year, owning_team=None, cap_hit=1, percentage=None)
    for year in (2009, 2010)
)


class TestContractIdentityIgnoresNearMisses:
    @pytest.fixture
    def decoys(self, database):
        """Each decoy differs from the incoming identity in one field."""
        with database.begin() as connection:
            add_player(connection, 20001, "Ann", "Alpha")
            for external_id, source in (
                (FIRST_ID, "capspace"),
                (FIRST_ID, None),
                ("ann-alpha:2009:2010:1", "capwages"),
                (None, "capwages"),
            ):
                contract_id = add_contract(
                    connection, 20001, external_id, source=source
                )
                for stored in DECOY_SEASONS:
                    add_season(connection, contract_id, stored)
        return read_raw_rows(database)

    def test_a_new_contract_is_created_beside_the_decoys(self, decoys, database):
        summary = save(
            snapshot(
                (
                    active_player("Ann Alpha", "ann-alpha"),
                    contract(season(2009, 80000000), season(2010, 90000000)),
                )
            )
        )

        assert summary == summary_of(players=1, contracts=1, seasons=2, created=3)
        after = read_raw_rows(database)
        assert after["contracts"][:-1] == decoys["contracts"]
        assert after["contract_seasons"][:-2] == decoys["contract_seasons"]
        created = after["contracts"][-1]
        assert created["external_id"] == FIRST_ID
        assert [
            (row["contract_id"], row["season_start_year"], row["cap_hit_cents"])
            for row in after["contract_seasons"][-2:]
        ] == [(created["id"], 2009, 80000000), (created["id"], 2010, 90000000)]


# Salary cap percentage.


class TestSalaryCapPercentage:
    @pytest.fixture
    def edited_caps(self, season_table, database):
        with database.begin() as connection:
            connection.execute(
                text("UPDATE seasons SET salary_cap_cents=0 WHERE start_year=2011")
            )
            connection.execute(
                text("UPDATE seasons SET salary_cap_cents=NULL WHERE start_year=2012")
            )

    def test_missing_or_zero_cap_leaves_the_percentage_empty(
        self, edited_caps, database
    ):
        save(
            snapshot(
                (
                    active_player("Ann Alpha", "ann-alpha"),
                    contract(
                        season(2009, 5680000000),
                        season(2010, 0),
                        season(2011, 100),
                        season(2012, 100),
                    ),
                )
            )
        )

        rows = read_table(
            database,
            "SELECT season_start_year,cap_percentage FROM contract_seasons ORDER BY 1",
        )
        assert [(row["season_start_year"], row["cap_percentage"]) for row in rows] == [
            (2009, Decimal("1.00000000")),
            (2010, Decimal("0.00000000")),
            (2011, None),
            (2012, None),
        ]

    def test_cap_hit_above_the_cap_rolls_back_the_whole_snapshot(
        self, season_table, database
    ):
        before = read_raw_rows(database)
        incoming = snapshot(
            ANN,
            (
                active_player("Over Cap", "over-cap", team="NYR"),
                contract(season(2009, 5680000001)),
            ),
        )

        with pytest.raises(ActiveSeasonCapError) as raised:
            save(incoming)

        assert raised.value.external_id == "over-cap:2009:2009:0"
        assert raised.value.season == 2009
        assert read_raw_rows(database) == before
        assert read_season_table(database) == season_table


# Player identity: which stored player a profile belongs to.


@dataclass(slots=True, kw_only=True, frozen=True)
class StoredPlayer:
    player_id: int
    first: str
    last: str
    born: str | None = None
    links: tuple[tuple[str, str], ...] = ()


@dataclass(slots=True, kw_only=True, frozen=True)
class IdentityCase:
    stored: tuple[StoredPlayer, ...]
    name: str = "Pat Doe"
    born: str | None = "1990-01-01"
    linked_to: int | None = None
    """The stored player the slug ends up on; None means a new player."""


PAT = StoredPlayer(player_id=20002, first="pAT", last="dOE", born="1990-01-01")


def pat(player_id=20002, born="1990-01-01", links=()):
    return StoredPlayer(
        player_id=player_id, first="Pat", last="Doe", born=born, links=links
    )


IDENTITY_CASES = [
    pytest.param(IdentityCase(stored=(PAT,), linked_to=20002), id="case-ignored"),
    pytest.param(
        IdentityCase(stored=(pat(born=None),), linked_to=20002), id="stored-born-empty"
    ),
    pytest.param(
        IdentityCase(stored=(pat(),), born=None, linked_to=20002),
        id="profile-born-empty",
    ),
    pytest.param(IdentityCase(stored=(pat(born="1991-01-01"),)), id="born-differs"),
    pytest.param(
        IdentityCase(stored=(pat(),), name="Doe, Pat", linked_to=20002),
        id="last-name-first",
    ),
    pytest.param(
        IdentityCase(
            stored=(StoredPlayer(player_id=20002, first="Cher", last="Unknown"),),
            name="Cher",
            linked_to=20002,
        ),
        id="single-word-name",
    ),
    pytest.param(
        IdentityCase(
            stored=(
                StoredPlayer(player_id=20002, first="Sam", last="Doe"),
                StoredPlayer(player_id=20003, first="Pat", last="Roe"),
            )
        ),
        id="half-a-name",
    ),
    pytest.param(IdentityCase(stored=(pat(), pat(20003))), id="two-compatible"),
    pytest.param(
        IdentityCase(stored=(pat(20003, born="1991-01-01"), pat()), linked_to=20002),
        id="one-of-two-compatible",
    ),
    pytest.param(
        IdentityCase(
            stored=(
                pat(born="1980-01-01", links=(("capwages", "pat-doe"),)),
                pat(20003),
            ),
            linked_to=20002,
        ),
        id="mapped-slug-beats-birth-date",
    ),
    pytest.param(
        IdentityCase(
            stored=(
                StoredPlayer(
                    player_id=20003,
                    first="Renamed",
                    last="Person",
                    links=(("capwages", "pat-doe"),),
                ),
                pat(),
            ),
            linked_to=20003,
        ),
        id="mapped-slug-beats-name",
    ),
    pytest.param(
        IdentityCase(
            stored=(
                StoredPlayer(
                    player_id=20003,
                    first="Other",
                    last="Source",
                    links=(("capspace", "pat-doe"),),
                ),
                pat(),
            ),
            linked_to=20002,
        ),
        id="other-source-mapping-ignored",
    ),
    pytest.param(
        IdentityCase(
            stored=(
                StoredPlayer(
                    player_id=20003,
                    first="Other",
                    last="Slug",
                    links=(("capwages", "pat-doe-2"),),
                ),
                pat(),
            ),
            linked_to=20002,
        ),
        id="other-slug-mapping-ignored",
    ),
]


class TestProfileIdentity:
    @pytest.fixture(params=IDENTITY_CASES)
    def case(self, request, database):
        """An unrelated player is stored first, born on a date no profile has."""
        stored = (
            StoredPlayer(player_id=20001, first="Zed", last="Zulu", born="1901-01-01"),
            *request.param.stored,
        )
        with database.begin() as connection:
            for player in stored:
                add_player(
                    connection,
                    player.player_id,
                    player.first,
                    player.last,
                    born=player.born,
                )
                for source, external_id in player.links:
                    add_link(connection, player.player_id, external_id, source=source)
        return request.param

    def test_slug_links_to_the_expected_player(self, case, database):
        before = read_raw_rows(database)
        profile = active_player(case.name, "pat-doe", team="", born=case.born)

        save(snapshot((profile, contract(season(2009, 80000000)))))

        after = read_raw_rows(database)
        capwages = read_table(
            database,
            """SELECT player_id FROM player_external_ids
                JOIN data_sources ds ON ds.id=source_id
               WHERE ds.code='capwages' AND external_id='pat-doe'""",
        )
        known = {row["id"] for row in before["players"]}
        linked = capwages[0]["player_id"]
        assert len(capwages) == 1
        assert (None if linked not in known else linked) == case.linked_to
        assert len(after["players"]) == len(known) + (case.linked_to is None)
        # A mapped slug never moves, so the contract shows which player was chosen.
        assert [row["player_id"] for row in after["contracts"]] == [linked]
        # No stored player other than a mapped, renamed one is rewritten.
        assert [
            row
            for row in after["players"]
            if row["id"] in known and row["id"] != case.linked_to
        ] == [row for row in before["players"] if row["id"] != case.linked_to]


class TestNameMatchWritesOnlyTheLink:
    @pytest.fixture
    def stored_links(self, database):
        """The player lacks data the profile has; two other links look alike."""
        with database.begin() as connection:
            add_player(connection, 20001, "Pat", "Doe")
            add_player(connection, 20009, "Other", "Person")
            add_link(connection, 20001, "pat-doe", slug="old-slug", name="Old Name")
            add_link(connection, 20009, "pat-doe", source="capspace")
            add_link(connection, 20009, "other-person")
        return read_raw_rows(database)

    def test_link_is_refreshed_and_the_player_is_left_alone(
        self, stored_links, database
    ):
        started = read_clock(database)

        save(
            snapshot(
                (
                    active_player(
                        "Pat  Doe",
                        "pat-doe",
                        team="",
                        position="D",
                        nation="CAN",
                        born="1990-01-01",
                    ),
                )
            )
        )

        stored = read_stored_rows(database, started)
        assert stored.players == {
            20001: player_row("Pat", "Doe") | KEPT_ROW,
            20009: player_row("Other", "Person") | KEPT_ROW,
        }
        assert stored.links == {
            ("capwages", "pat-doe"): link_row(
                20001, "pat-doe", "Pat  Doe", slug="pat-doe"
            )
            | UPDATED_ROW,
            ("capspace", "pat-doe"): link_row(20009, "pat-doe", None, source="capspace")
            | KEPT_ROW,
            ("capwages", "other-person"): link_row(20009, "other-person", None)
            | KEPT_ROW,
        }

    def test_unmapped_match_inserts_the_link(self, database):
        with database.begin() as connection:
            add_player(connection, 20001, "Pat", "Doe")
        started = read_clock(database)

        save(snapshot((active_player("Pat Doe", "pat-doe", team=""),)))

        stored = read_stored_rows(database, started)
        assert stored.links == {
            ("capwages", "pat-doe"): link_row(
                20001, "pat-doe", "Pat Doe", slug="pat-doe"
            )
            | NEW_ROW
        }


@dataclass(slots=True, kw_only=True, frozen=True)
class MappedUpdateCase:
    stored: Mapping[str, str]
    profile: ActivePlayer
    expected: dict[str, object]


def renamed(name, *, position="C", nation=None, born=None):
    return active_player(
        name, "old-hand", team="", position=position, nation=nation, born=born
    )


STORED_VALUES = {
    "born": "1980-05-06",
    "position": "D",
    "nation": "USA",
    "shoots": "L",
}
MAPPED_CASES = [
    pytest.param(
        MappedUpdateCase(
            stored={},
            profile=renamed(
                "New Name", position="G", nation="Finland FIN", born="1990-01-01"
            ),
            expected=player_row(
                "New", "Name", born=date(1990, 1, 1), position="G", nation="FIN"
            ),
        ),
        id="empty-columns-filled",
    ),
    pytest.param(
        MappedUpdateCase(
            stored=STORED_VALUES,
            profile=renamed("New Name", position="R", nation="swe", born="1990-01-01"),
            expected=player_row(
                "New",
                "Name",
                born=date(1990, 1, 1),
                position="RW",
                nation="SWE",
                shoots="L",
            ),
        ),
        id="stored-values-replaced",
    ),
    pytest.param(
        MappedUpdateCase(
            stored=STORED_VALUES,
            profile=renamed("New Name", position="X", nation="12"),
            expected=player_row(
                "New",
                "Name",
                born=date(1980, 5, 6),
                position="D",
                nation="USA",
                shoots="L",
            ),
        ),
        id="stored-values-kept",
    ),
    pytest.param(
        MappedUpdateCase(
            stored={},
            profile=renamed("Surname,"),
            expected=player_row("Old", "Surname", position="C"),
        ),
        id="no-first-name",
    ),
    pytest.param(
        MappedUpdateCase(
            stored={},
            profile=renamed(",Forename", position=""),
            expected=player_row("Forename", "Hand"),
        ),
        id="no-last-name",
    ),
    # A one-word name carries no last name, so the stored one stays.
    pytest.param(
        MappedUpdateCase(
            stored={},
            profile=renamed("Mononym", position=""),
            expected=player_row("Mononym", "Hand"),
        ),
        id="one-word-name",
    ),
    pytest.param(
        MappedUpdateCase(
            stored={},
            profile=renamed("Mononym Unknown", position=""),
            expected=player_row("Mononym", "Unknown"),
        ),
        id="last-name-unknown",
    ),
]


class TestMappedSlugWithAnotherNameUpdatesThePlayer:
    @pytest.fixture(params=MAPPED_CASES)
    def case(self, request, database):
        with database.begin() as connection:
            add_player(
                connection,
                20001,
                "Old",
                "Hand",
                born=request.param.stored.get("born"),
                position=request.param.stored.get("position"),
                nation=request.param.stored.get("nation"),
                shoots=request.param.stored.get("shoots"),
            )
            add_player(connection, 20009, "Other", "Person")
            add_link(connection, 20009, "old-hand", source="capspace")
            add_link(connection, 20009, "other-person")
            add_link(connection, 20001, "old-hand", slug="kept", name="Old Hand")
        return request.param

    def test_only_the_mapped_player_changes(self, case, database):
        before = read_raw_rows(database)
        started = read_clock(database)

        save(snapshot((case.profile,)))

        stored = read_stored_rows(database, started)
        assert stored.players == {
            20001: case.expected | UPDATED_ROW,
            20009: player_row("Other", "Person") | KEPT_ROW,
        }
        # The link itself is not rewritten on this path.
        assert (
            read_raw_rows(database)["player_external_ids"]
            == (before["player_external_ids"])
        )


class TestNewPlayerWithHalfAName:
    @pytest.mark.parametrize(
        ("name", "first", "last"),
        [
            pytest.param("Solo,", "Unknown", "Solo", id="no-first-name"),
            pytest.param(",Solo", "Solo", "Unknown", id="no-last-name"),
            pytest.param("Solo", "Solo", "Unknown", id="one-word-name"),
        ],
    )
    def test_the_missing_part_is_stored_as_unknown(self, database, name, first, last):
        started = read_clock(database)

        save(snapshot((active_player(name, "solo", team="", position=""),)))

        stored = read_stored_rows(database, started)
        assert stored.players == {"new:solo": player_row(first, last) | NEW_ROW}
        assert stored.links == {
            ("capwages", "solo"): link_row("new:solo", "solo", name, slug="solo")
            | NEW_ROW
        }


class TestNamesakesInOneSnapshot:
    @pytest.mark.parametrize(
        ("second_born", "second_player"),
        [
            pytest.param("1990-01-01", "new:pat-doe", id="same-person"),
            pytest.param(None, "new:pat-doe", id="born-unknown"),
            pytest.param("2000-02-02", "new:pat-doe-2", id="born-differs"),
        ],
    )
    def test_second_profile_is_matched_against_the_player_just_created(
        self, database, second_born, second_player
    ):
        started = read_clock(database)

        save(
            snapshot(
                (active_player("Pat Doe", "pat-doe", team="", born="1990-01-01"),),
                (active_player("PAT DOE", "pat-doe-2", team="", born=second_born),),
            )
        )

        stored = read_stored_rows(database, started)
        assert {key[1]: row["player_id"] for key, row in stored.links.items()} == {
            "pat-doe": "new:pat-doe",
            "pat-doe-2": second_player,
        }
        assert len(stored.players) == len({"new:pat-doe", second_player})


# Teams.


class TestTeamsNamedByTheSnapshot:
    @pytest.fixture
    def stored_teams(self, database):
        with database.begin() as connection:
            add_team(
                connection,
                901,
                "DET",
                name="Detroit Red Wings",
                city="Detroit",
                nhl=17,
                franchise=17,
            )
            add_team(connection, 902, "NYR", name="New York Rangers")

    def test_details_are_kept_and_only_named_teams_are_written(
        self, stored_teams, database
    ):
        started = read_clock(database)

        save(
            snapshot(
                (
                    active_player("Ann Alpha", "ann-alpha", team="DET"),
                    contract(season(2009, 80000000), signing_team="BOS"),
                ),
                (active_player("Bo Beta", "bo-beta", team="TOR"),),
                (active_player("Cy Gamma", "cy-gamma", team="ALL"),),
            )
        )

        stored = read_stored_rows(database, started)
        assert stored.teams == {
            "DET": team_row(
                "DET",
                name="Detroit Red Wings",
                city="Detroit",
                nhl=17,
                franchise=17,
            )
            | UPDATED_ROW,
            "NYR": team_row("NYR", name="New York Rangers") | KEPT_ROW,
            "BOS": team_row("BOS") | NEW_ROW,
            "TOR": team_row("TOR") | NEW_ROW,
        }


class TestStoredInputsCountOnlyTeamsWithDetails:
    @pytest.mark.parametrize(
        "detail",
        [
            pytest.param({"name": "Detroit Red Wings"}, id="name"),
            pytest.param({"city": "Detroit"}, id="city"),
            pytest.param({"nhl": 17}, id="nhl-team-id"),
            pytest.param({"franchise": 12}, id="nhl-franchise-id"),
        ],
    )
    def test_one_detail_is_enough_to_count_a_team(self, detail, database):
        with database.begin() as connection:
            add_team(connection, 901, "DET", **detail)
            # As a save inserts a missing team, with only its abbreviation.
            add_team(connection, 902, "NYR")

            stored = load_contract_inputs(connection)

        assert stored.team_ids == {"DET": 901}


# The full run: index page, profile pages and one failed profile.


def next_data(page_props):
    return (
        '<script id="__NEXT_DATA__" type="application/json">'
        + json.dumps({"props": {"pageProps": page_props}})
        + "</script>"
    )


def index_row(name, slug, team, position, nation, born):
    return [
        name,
        slug,
        team,
        position,
        *[None] * 3,
        nation,
        *[None] * 22,
        born,
    ]


RUN_SEASON = {"season": "2009-10", "capHit": "$800,000", "nhlSalary": "$750,000"}
RUN_CONTRACT = {
    "type": "Entry Level",
    "value": "$1,700,000.005",
    "expiryStatus": "RFA",
    "signingDate": "2009-07-01",
    "signingTeam": "BOS",
    "details": [RUN_SEASON, {"season": "2010-11", "capHit": "$900,000"}],
}


@dataclass(slots=True, kw_only=True, frozen=True)
class PageResponse(SavedResponse):
    @property
    def content(self) -> bytes:
        return self.text.encode()


@dataclass(slots=True, kw_only=True, frozen=True)
class SiteSession:
    pages: Mapping[str, str]
    requests: list[str] = field(default_factory=list)

    def get(self, url: str, *, timeout: float) -> PageResponse:
        self.requests.append(url)
        body = self.pages.get(url.rsplit("/", 1)[-1])
        return PageResponse(
            status_code=404 if body is None else 200,
            headers={},
            text="" if body is None else body,
            url=url,
        )


class TestRunWritesTheSiteAndTheFailedPlayer:
    @pytest.fixture
    def session(self, database):
        return SiteSession(
            pages={
                "active": next_data(
                    {
                        "playersArray": [
                            index_row(
                                "Ann Alpha",
                                "ann-alpha",
                                "DET",
                                "L",
                                "SWE",
                                "95-3-4",
                            ),
                            index_row("Cy Gamma", "cy-gamma", "DET", "G", None, None),
                        ]
                    }
                ),
                "ann-alpha": next_data(
                    {"player": {"slug": "ann-alpha", "contracts": [RUN_CONTRACT]}}
                ),
            }
        )

    def test_parsed_pages_reach_every_column(
        self, session, database, monkeypatch, tmp_path
    ):
        monkeypatch.setenv("TRADEVALUE_STORAGE_ROOT", str(tmp_path))
        started = read_clock(database)

        summary = ingestion.ingest_capwages(
            session, minimum_players=2, minimum_profile_success_ratio=0.5
        )

        assert summary == summary_of(
            players=2, contracts=1, seasons=2, created=3, failures=1
        )
        stored = read_stored_rows(database, started)
        key = "ann-alpha:2009:2010:0"
        assert stored.teams == stamped(
            {"BOS": team_row("BOS"), "DET": team_row("DET")}, NEW_ROW
        )
        assert stored.players == {
            "new:ann-alpha": player_row(
                "Ann", "Alpha", born=date(1995, 3, 4), position="LW", nation="SWE"
            )
            | NEW_ROW,
            "new:cy-gamma": player_row("Cy", "Gamma", position="G") | NEW_ROW,
        }
        assert stored.links == stamped(
            {
                ("capwages", "ann-alpha"): link_row(
                    "new:ann-alpha", "ann-alpha", "Ann Alpha", slug="ann-alpha"
                ),
                ("capwages", "cy-gamma"): link_row(
                    "new:cy-gamma", "cy-gamma", "Cy Gamma", slug="cy-gamma"
                ),
            },
            NEW_ROW,
        )
        assert stored.contracts == {
            ("capwages", key): contract_row(
                "new:ann-alpha",
                key,
                signing_team="BOS",
                start=2009,
                end=2010,
                term=2,
                average=80000000,
                kind="Entry Level",
                expiry="RFA",
                total=170000000,
                entry=True,
                payload=RUN_CONTRACT,
                signed_on=date(2009, 7, 1),
            )
            | NEW_ROW
        }
        assert stored.seasons == stamped(
            {
                ("capwages", key, 2009): season_row(
                    2009,
                    owning_team="DET",
                    cap_hit=80000000,
                    percentage="0.01408451",
                    base=75000000,
                    cash=75000000,
                    clauses=clauses_of(),
                ),
                ("capwages", key, 2010): season_row(
                    2010,
                    owning_team="DET",
                    cap_hit=90000000,
                    percentage="0.01515152",
                    clauses=clauses_of(),
                ),
            },
            NEW_ROW,
        )
        # Each key is the URL, then the digest of the stored caps and teams.
        assert sorted(row["external_key"].split(" ")[0] for row in stored.records) == [
            "https://capwages.com/players/active",
            "https://capwages.com/players/ann-alpha",
        ]


# The stored-snapshot summary.


class TestSummaryCountsOnlyCapWagesRows:
    @pytest.fixture
    def other_sources(self, database):
        with database.begin() as connection:
            for player_id in (20001, 20002, 20003):
                add_player(connection, player_id, "Player", str(player_id))
            add_link(connection, 20003, "three", source="capspace")
            # A CapWages player with no CapWages contract still counts.
            add_link(connection, 20003, "no-contract")
            for external_id, source in (("spaced", "capspace"), ("manual", None)):
                contract_id = add_contract(
                    connection, 20003, external_id, source=source
                )
                for stored in DECOY_SEASONS:
                    add_season(connection, contract_id, stored)

    @pytest.fixture
    def capwages_rows(self, other_sources, database):
        with database.begin() as connection:
            add_link(connection, 20001, "one")
            add_link(connection, 20001, "one-2")
            add_link(connection, 20002, "two")
            first = add_contract(connection, 20001, "first")
            second = add_contract(connection, 20001, "second")
            add_contract(connection, 20002, "third")
            add_contract(connection, 20002, "fourth")
            add_season(connection, first, DECOY_SEASONS[0])
            add_season(connection, second, DECOY_SEASONS[0])
            add_season(connection, second, DECOY_SEASONS[1])

    def test_each_count_is_limited_to_the_source(self, capwages_rows):
        assert load_capwages_summary() == {
            "players": 3,
            "contracts": 4,
            "contract_seasons": 3,
            "cached": 1,
        }

    def test_contracts_from_other_sources_are_not_a_snapshot(self, other_sources):
        with pytest.raises(MissingSourceSnapshotError):
            load_capwages_summary()
