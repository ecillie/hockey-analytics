"""Every row the roster-status backfill writes, driven through sync_roster_status."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import func, insert, select

from app.db.database import open_database_connection_transaction
from app.db.models.ingestion import DataSource
from app.db.models.players import LtirOverride, Player, PlayerExternalId
from app.ingestor.derived.roster_status.domain import (
    ExternalRosterPlayer,
    FetchResult,
    RosterStatus,
)
from app.ingestor.derived.roster_status.errors import IncompleteRosterFeedError
from app.ingestor.derived.roster_status.populate_roster_status import (
    sync_roster_status,
)
from app.ingestor.derived.roster_status.repository import (
    PostgresRosterRepository,
)
from app.ingestor.derived.roster_status.tests.fakes import FixedRosterFeed

pytestmark = pytest.mark.integration

# Long past, so a backfill that used today's date would pick other LTIR overrides.
AS_OF = date(2020, 1, 15)
SEEDED_AT = datetime(2000, 1, 1, tzinfo=UTC)
DAY = timedelta(days=1)
STAMPED = {"roster_status_updated_at": "run", "updated_at": "run"}


@dataclass(slots=True, kw_only=True, frozen=True)
class SeededPlayer:
    player_id: int
    first: str
    last: str
    born: date | None = None
    status: str = "UNKNOWN"
    links: tuple[tuple[str, str], ...] = ()
    """Stored external ids as (source code, external id)."""
    ltir: tuple[tuple[date, date | None], ...] = ()
    """LTIR overrides as (start date, end date)."""


def seed(engine, *players):
    """Insert players with every column filled, so an overwrite would show."""
    with engine.begin() as connection:
        sources = {
            row.code: row.id
            for row in connection.execute(select(DataSource.code, DataSource.id))
        }
        for player in players:
            connection.execute(
                insert(Player).values(
                    id=player.player_id,
                    first_name=player.first,
                    last_name=player.last,
                    birth_date=player.born,
                    primary_position="D",
                    shoots_catches="R",
                    nationality="SWE",
                    active=False,
                    roster_status=player.status,
                    roster_status_updated_at=SEEDED_AT,
                    created_at=SEEDED_AT,
                    updated_at=SEEDED_AT,
                )
            )
            for source, external_id in player.links:
                connection.execute(
                    insert(PlayerExternalId).values(
                        player_id=player.player_id,
                        source_id=sources[source],
                        external_id=external_id,
                        source_slug=f"slug-{external_id}",
                        source_name=f"stored {external_id}",
                        created_at=SEEDED_AT,
                        updated_at=SEEDED_AT,
                    )
                )
            for start, end in player.ltir:
                connection.execute(
                    insert(LtirOverride).values(
                        player_id=player.player_id, start_date=start, end_date=end
                    )
                )


def read_clock(engine):
    with engine.connect() as connection:
        return connection.execute(select(func.clock_timestamp())).scalar_one()


def read_players(engine):
    table = Player.__table__
    with engine.connect() as connection:
        rows = connection.execute(select(table).order_by(table.c.id)).mappings()
        return {row["id"]: dict(row) for row in rows}


def read_links(engine):
    """Every external id row, in insert order, with its source code."""
    table = PlayerExternalId.__table__
    statement = (
        select(table, DataSource.code.label("source"))
        .join(DataSource, DataSource.id == table.c.source_id)
        .order_by(table.c.id)
    )
    with engine.connect() as connection:
        return [dict(row) for row in connection.execute(statement).mappings()]


def label_run_times(row, started, finished):
    labelled = dict(row)
    for column in ("roster_status_updated_at", "created_at", "updated_at"):
        value = labelled.get(column)
        if value is not None and started <= value <= finished:
            labelled[column] = "run"
    return labelled


def feed(*items, errors=()):
    return FixedRosterFeed(result=FetchResult(items=items, errors=errors))


def listed(external_id, name, born=None):
    return ExternalRosterPlayer(
        external_id=external_id, full_name=name, birth_date=born
    )


def sync(nhl, ahl):
    return sync_roster_status(nhl_service=nhl, ahl_service=ahl, as_of=AS_OF)


def summary_of(*, preserved, active=0, minors=0, ltir=0, unknown=0):
    updated = active + minors + ltir + unknown
    return {
        "statuses_updated": updated,
        "active_count": active,
        "minors_count": minors,
        "ltir_count": ltir,
        "unknown_count": unknown,
        "preserved_count": preserved,
        "nhl_complete": True,
        "ahl_complete": True,
        "errors": (),
        "records_read": updated + preserved,
        "records_updated": updated,
        "records_skipped": preserved,
    }


# One player for each status outcome, and one the feeds say nothing about.

ACTIVE_ID, MINORS_ID, NAMED_ID, INJURED_ID, GONE_ID, UNDECIDED_ID = range(101, 107)
OUTCOMES = {
    ACTIVE_ID: "ACTIVE",
    MINORS_ID: "MINORS",
    NAMED_ID: "MINORS",
    INJURED_ID: "LTIR",
    GONE_ID: "UNKNOWN",
}
OTHER_STATUSES = {
    ACTIVE_ID: "MINORS",
    MINORS_ID: "ACTIVE",
    NAMED_ID: "UNKNOWN",
    INJURED_ID: "ACTIVE",
    GONE_ID: "ACTIVE",
}
CAM_BORN = date(1998, 3, 2)
DEE_BORN = date(1991, 11, 30)


def outcome_players(prior: Mapping[int, str]):
    return (
        # Of two NHL ids the greater one counts, and a later-sorting id from
        # another source must not replace it.
        SeededPlayer(
            player_id=ACTIVE_ID,
            first="Ann",
            last="Active",
            status=prior[ACTIVE_ID],
            links=(("nhl", "9101"), ("nhl", "9100"), ("capwages", "zz-ann")),
        ),
        SeededPlayer(
            player_id=MINORS_ID,
            first="Ben",
            last="Minors",
            status=prior[MINORS_ID],
            links=(("nhl", "9102"), ("ahl", "7102")),
        ),
        # No stored id: found in the AHL feed by name and birth date.
        SeededPlayer(
            player_id=NAMED_ID,
            first="Cam",
            last="Clark",
            born=CAM_BORN,
            status=prior[NAMED_ID],
        ),
        SeededPlayer(
            player_id=INJURED_ID,
            first="Dee",
            last="Injured",
            born=DEE_BORN,
            status=prior[INJURED_ID],
            links=(("nhl", "9104"),),
            ltir=((AS_OF - 30 * DAY, None),),
        ),
        SeededPlayer(
            player_id=GONE_ID,
            first="Eli",
            last="Gone",
            status=prior[GONE_ID],
            links=(("nhl", "9105"),),
        ),
        # Another source's id equals a rostered NHL id.
        SeededPlayer(
            player_id=UNDECIDED_ID,
            first="Fay",
            last="Undecided",
            status="ACTIVE",
            links=(("capwages", "9101"),),
        ),
    )


NHL_ITEMS = (listed("9101", "Ann Active"), listed("9104", "Dee Injured"))
AHL_ITEMS = (
    listed("7102", "Ben Minors"),
    listed("7103", "Cam Clárk", CAM_BORN),
    listed("7104", "DEE INJURED", DEE_BORN),
)
NHL_FEED = feed(*NHL_ITEMS)
AHL_FEED = feed(*AHL_ITEMS)


class TestEachStatusOutcome:
    """Rejects a rewrite that stamps only changed statuses, writes another column,
    reads an id from the wrong source or drops players that have no id."""

    @pytest.fixture(
        params=[
            pytest.param(OTHER_STATUSES, id="status-changes"),
            pytest.param(OUTCOMES, id="status-already-stored"),
        ]
    )
    def stored_players(self, request, database):
        seed(database, *outcome_players(request.param))
        return read_players(database)

    def test_decided_players_get_status_and_both_times_and_nothing_else(
        self, stored_players, database
    ):
        started = read_clock(database)

        summary = sync(NHL_FEED, AHL_FEED)

        finished = read_clock(database)
        after = read_players(database)
        assert summary == summary_of(active=1, minors=2, ltir=1, unknown=1, preserved=1)
        expected = {
            player_id: stored_players[player_id] | {"roster_status": status} | STAMPED
            for player_id, status in OUTCOMES.items()
        }
        expected[UNDECIDED_ID] = stored_players[UNDECIDED_ID]
        assert {
            player_id: label_run_times(row, started, finished)
            for player_id, row in after.items()
        } == expected
        # One transaction time stamps the players and the new external ids.
        new_links = [
            row
            for row in read_links(database)
            if row["external_id"] in ("7103", "7104")
        ]
        assert len(new_links) == 2
        player_times = {
            after[player_id][column] for player_id in OUTCOMES for column in STAMPED
        }
        link_times = {
            row[column] for row in new_links for column in ("created_at", "updated_at")
        }
        assert len(player_times | link_times) == 1


# What the repository hands to the classifier.

LOADED_STATUSES = {
    501: RosterStatus.ACTIVE,
    502: RosterStatus.MINORS,
    503: RosterStatus.LTIR,
    504: RosterStatus.UNKNOWN,
}


class TestLoadedPlayers:
    """Rejects a rewrite that loads a status as a plain string, which compares
    equal to the enum member without being it."""

    @pytest.fixture
    def loaded(self, database):
        seed(
            database,
            *(
                SeededPlayer(
                    player_id=player_id,
                    first="Lou",
                    last="Loaded",
                    status=status.database_value,
                )
                for player_id, status in LOADED_STATUSES.items()
            ),
        )
        with open_database_connection_transaction() as connection:
            players = PostgresRosterRepository(connection=connection).load_players()
        return {player.id: player.roster_status for player in players}

    def test_each_stored_status_is_the_enum_member(self, loaded):
        assert loaded.keys() == LOADED_STATUSES.keys()
        for player_id, status in LOADED_STATUSES.items():
            assert loaded[player_id] is status


# AHL external ids.


def added_link(player_id, external_id, name):
    return {
        "player_id": player_id,
        "source": "ahl",
        "external_id": external_id,
        "source_slug": None,
        "source_name": name,
        "created_at": "run",
        "updated_at": "run",
    }


def external_id_of(row):
    return row["external_id"]


def without_surrogate_ids(row):
    """The joined source code stands in for source_id."""
    return {
        column: value
        for column, value in row.items()
        if column not in ("id", "source_id")
    }


class TestAhlExternalIds:
    """Rejects a rewrite that stores the player's own name or a slug, inserts only
    one match, or updates or duplicates a row on a later run."""

    @pytest.fixture
    def stored_links(self, database):
        seed(database, *outcome_players(OTHER_STATUSES))
        return read_links(database)

    def test_each_new_match_adds_one_row_with_the_feed_name(
        self, stored_links, database
    ):
        started = read_clock(database)

        sync(NHL_FEED, AHL_FEED)

        finished = read_clock(database)
        after = read_links(database)
        assert after[: len(stored_links)] == stored_links
        added = [
            without_surrogate_ids(label_run_times(row, started, finished))
            for row in after[len(stored_links) :]
        ]
        assert sorted(added, key=external_id_of) == [
            added_link(NAMED_ID, "7103", "Cam Clárk"),
            added_link(INJURED_ID, "7104", "DEE INJURED"),
        ]

    def test_a_second_run_neither_adds_nor_changes_a_row(self, stored_links, database):
        sync(NHL_FEED, AHL_FEED)
        first = read_links(database)
        renamed = feed(
            listed("7102", "Benjamin Minors"),
            listed("7103", "Cameron Clark", CAM_BORN),
            listed("7104", "Dee Injured", DEE_BORN),
        )

        sync(NHL_FEED, renamed)

        assert len(first) == len(stored_links) + 2
        assert read_links(database) == first


class TestAhlIdAnotherPlayerHolds:
    """A player with two AHL ids is matched by the greater one only.

    Rejects a rewrite that takes the lesser id or moves the row on conflict."""

    HOLDER_ID = 201
    NAMESAKE_ID = 202

    @pytest.fixture
    def stored(self, database):
        seed(
            database,
            SeededPlayer(
                player_id=self.HOLDER_ID,
                first="Gus",
                last="Holder",
                links=(("ahl", "7100"), ("ahl", "7900")),
            ),
            SeededPlayer(
                player_id=self.NAMESAKE_ID, first="Hal", last="Namesake", born=CAM_BORN
            ),
        )
        return read_players(database), read_links(database)

    def test_the_row_stays_with_its_holder(self, stored, database):
        players, links = stored

        summary = sync(feed(), feed(listed("7100", "Hal Namesake", CAM_BORN)))

        after = read_players(database)
        assert summary == summary_of(minors=1, preserved=1)
        assert read_links(database) == links
        assert after[self.NAMESAKE_ID]["roster_status"] == "MINORS"
        assert after[self.HOLDER_ID] == players[self.HOLDER_ID]


class TestRunWithNothingToWrite:
    """Rejects a rewrite that drops the empty-input guards: SQLAlchemy raises
    when an UPDATE with bound parameters is executed with an empty list."""

    @pytest.fixture
    def stored(self, database):
        seed(
            database,
            SeededPlayer(player_id=301, first="Ida", last="Idle", status="MINORS"),
            SeededPlayer(player_id=302, first="Jo", last="Idle", status="LTIR"),
        )
        return read_players(database), read_links(database)

    def test_players_and_external_ids_are_untouched(self, stored, database):
        summary = sync(feed(), feed())

        assert summary == summary_of(preserved=2)
        assert (read_players(database), read_links(database)) == stored


# LTIR overrides. The player is on the NHL roster, so ACTIVE means "not honoured".

LTIR_CASES = [
    pytest.param(((AS_OF, None),), "LTIR", id="starts-on-the-date-open-ended"),
    pytest.param(((AS_OF - 10 * DAY, AS_OF),), "LTIR", id="ends-on-the-date"),
    pytest.param(((AS_OF, AS_OF),), "LTIR", id="only-the-date"),
    pytest.param(((AS_OF - DAY, AS_OF + DAY),), "LTIR", id="spans-the-date"),
    pytest.param(
        ((AS_OF - 90 * DAY, AS_OF - 60 * DAY), (AS_OF - DAY, None)),
        "LTIR",
        id="expired-beside-active",
    ),
    pytest.param(((AS_OF - 10 * DAY, AS_OF - DAY),), "ACTIVE", id="ended-day-before"),
    pytest.param(((AS_OF + DAY, None),), "ACTIVE", id="starts-day-after"),
]


class TestLtirOverrideDates:
    """Rejects a rewrite with an exclusive boundary, one that loses open-ended
    overrides, or one that compares against today instead of the given date."""

    @pytest.mark.parametrize(("overrides", "status"), LTIR_CASES)
    def test_only_an_override_covering_the_date_is_honoured(
        self, database, overrides, status
    ):
        seed(
            database,
            SeededPlayer(
                player_id=401,
                first="Kit",
                last="Cover",
                links=(("nhl", "9401"),),
                ltir=overrides,
            ),
        )

        summary = sync(feed(listed("9401", "Kit Cover")), feed())

        assert read_players(database)[401]["roster_status"] == status
        assert summary == summary_of(
            ltir=int(status == "LTIR"), active=int(status == "ACTIVE"), preserved=0
        )


# An incomplete feed still classifies some players, and none of it may persist.


class TestIncompleteFeed:
    """Rejects a rewrite that commits a write before the feeds are checked."""

    @pytest.fixture
    def stored(self, database):
        seed(database, *outcome_players(OTHER_STATUSES))
        return read_players(database), read_links(database)

    @pytest.mark.parametrize(
        ("nhl_errors", "ahl_errors"),
        [
            pytest.param(("NHL team failed",), (), id="nhl-incomplete"),
            pytest.param((), ("AHL team failed",), id="ahl-incomplete"),
        ],
    )
    def test_raises_and_writes_no_player_or_external_id(
        self, stored, database, nhl_errors, ahl_errors
    ):
        with pytest.raises(IncompleteRosterFeedError) as raised:
            sync(
                feed(*NHL_ITEMS, errors=nhl_errors), feed(*AHL_ITEMS, errors=ahl_errors)
            )

        assert raised.value.errors == nhl_errors + ahl_errors
        assert (read_players(database), read_links(database)) == stored
