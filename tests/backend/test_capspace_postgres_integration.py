from collections.abc import Generator, Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
import json
import pytest
from app.ingestor.sources.capspace import client as capspace_client
from app.ingestor.pipeline.contracts.domain import (
    Candidate,
    CandidateSelection,
    ContractSeason,
    HistoricalContractOptions,
    ParsedContract,
    ProfileSource,
    build_parsed_profile,
)
from app.ingestor.pipeline.contracts.tests.fixtures import SavedResponse
from app.util.config import AppEnvironment, DatabaseSettings
from app.ingestor.pipeline.contracts.errors import ProfileFailureRatioError
from app.ingestor.pipeline.errors import MissingSourceSnapshotError
from app.ingestor.pipeline.landing import force_reload
from app.ingestor.pipeline.tracking.ingestion_tracking import current_run_id
from app.ingestor.pipeline.contracts import repository as persistence
from sqlalchemy import event, text
from app.ingestor.pipeline.contracts.tests.postgres import (
    FixtureSession,
    HistoricalFixtureSession,
    ContractPreviewScenario,
    ContractConflictScenario,
    open_contract_scenario,
    seed_player,
    count_contract_rows,
)

FIXTURE = Path(__file__).parent.joinpath(
    "fixtures", "ingestion", "capspace_datsyuk.html"
)
pytestmark = pytest.mark.usefixtures("raw_storage")


class TestFirstApplySecondRunIsIdempotentAndGapDriven:
    @pytest.fixture
    def scenario(self, database):
        seed_player(database, 8001)
        session = FixtureSession(body=FIXTURE.read_text(encoding="utf-8"))
        return session

    @pytest.mark.integration
    def test_first_apply_second_run_is_idempotent_and_gap_driven(
        self, scenario, database
    ):
        session = scenario
        first = capspace_client.run_contract_sync(
            session, dry_run=False, first_season=2008, last_season=2009, workers=1
        )
        first_counts = count_contract_rows(database)
        second = capspace_client.run_contract_sync(
            session, dry_run=False, first_season=2008, last_season=2009, workers=1
        )

        assert first["contracts_created"] == 1
        assert first["contract_seasons_created"] == 2
        assert first["profiles_requested"] == 1
        assert second["candidate_players"] == 0
        assert session.calls == 1
        assert count_contract_rows(database) == first_counts

        with database.connect() as connection:
            row = connection.execute(
                text(
                    "SELECT c.total_value_cents,cs.cap_hit_cents,cs.base_salary_cents,cs.signing_bonus_cents,cs.performance_bonus_cents,cs.cap_percentage,cs.clauses->>'clause' FROM contracts c JOIN contract_seasons cs ON cs.contract_id=c.id WHERE cs.season_start_year=2008"
                )
            ).one()
        assert row[0:5] == (4_690_000_000, 670_000_000, 670_000_000, 0, 0)
        assert float(row[5]) == pytest.approx(670_000_000 / 5_670_000_000)
        assert row[6] == "NMC"


class TestExistingContractGetsMissingSeasonWithoutOverwrite:
    @pytest.fixture
    def scenario(self, database):
        seed_player(database, 8002)
        with database.begin() as connection:
            source_id = connection.execute(
                text("SELECT id FROM data_sources WHERE code='capwages'")
            ).scalar_one()
            connection.execute(
                text(
                    "INSERT INTO contracts (id,player_id,signing_team_id,source_id,external_id,signed_on,start_season,end_season,term_years,total_value_cents) VALUES (9100,8002,900,:s,'trusted','2007-04-06',2008,2009,7,4690000000)"
                ),
                {"s": source_id},
            )
            connection.execute(
                text(
                    "INSERT INTO contract_seasons (contract_id,season_start_year,owning_team_id,base_salary_cents,cap_hit_cents) VALUES (9100,2008,900,670000000,670000000)"
                )
            )

        first = count_contract_rows(database)
        return first

    @pytest.fixture
    def preview_session(self):
        return FixtureSession(body=FIXTURE.read_text(encoding="utf-8"))

    @pytest.fixture
    def apply_session(self):
        return FixtureSession(body=FIXTURE.read_text(encoding="utf-8"))

    @pytest.mark.integration
    def test_existing_contract_gets_missing_season_without_overwrite(
        self, scenario, database, preview_session, apply_session
    ):
        first = scenario
        preview = capspace_client.run_contract_sync(
            preview_session,
            dry_run=True,
            first_season=2008,
            last_season=2009,
            workers=1,
        )

        assert preview["contract_seasons_created"] == 1
        assert count_contract_rows(database) == first

        result = capspace_client.run_contract_sync(
            apply_session,
            dry_run=False,
            first_season=2008,
            last_season=2009,
            workers=1,
        )

        assert result.get("contracts_created", 0) == 0
        assert result["contracts_matched"] == 1
        assert count_contract_rows(database)[0] == first[0]
        with database.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT count(*) FROM contract_seasons WHERE contract_id=9100")
                ).scalar_one()
                == 2
            )
            assert (
                connection.execute(
                    text(
                        "SELECT base_salary_cents FROM contract_seasons WHERE contract_id=9100 AND season_start_year=2008"
                    )
                ).scalar_one()
                == 670000000
            )


class TestDryRunAndConflictAreMutationFree:
    @pytest.fixture
    def scenario(self, database):
        seed_player(database, 8003)
        session = FixtureSession(body=FIXTURE.read_text(encoding="utf-8"))
        before = count_contract_rows(database)
        return ContractPreviewScenario(session=session, before=before)

    @pytest.fixture
    def conflicting_session(self):
        return FixtureSession(body=FIXTURE.read_text(encoding="utf-8"))

    @pytest.fixture
    def conflict(self, scenario, database):
        preview = capspace_client.run_contract_sync(
            scenario.session,
            dry_run=True,
            first_season=2008,
            last_season=2008,
            workers=1,
        )
        after_preview = count_contract_rows(database)
        with database.begin() as connection:
            source_id = connection.execute(
                text("SELECT id FROM data_sources WHERE code='capwages'")
            ).scalar_one()
            connection.execute(
                text(
                    "INSERT INTO contracts (id,player_id,signing_team_id,source_id,external_id,start_season,end_season,term_years,total_value_cents) VALUES (9101,8003,900,:s,'conflict',2008,2009,7,1)"
                ),
                {"s": source_id},
            )
        return ContractConflictScenario(
            before=scenario.before, after_preview=after_preview, preview=preview
        )

    @pytest.mark.integration
    def test_dry_run_and_conflict_are_mutation_free(
        self, conflict, database, conflicting_session
    ):
        assert conflict.preview["records_created"] == 0
        assert conflict.after_preview == conflict.before
        result = capspace_client.run_contract_sync(
            conflicting_session,
            dry_run=False,
            first_season=2008,
            last_season=2009,
            workers=1,
        )
        assert result.get("reconciliation_conflicts", 0) == 1, result
        with database.connect() as connection:
            assert (
                connection.execute(
                    text("SELECT total_value_cents FROM contracts WHERE id=9101")
                ).scalar_one()
                == 1
            )
            assert (
                connection.execute(
                    text("SELECT count(*) FROM contract_seasons WHERE contract_id=9101")
                ).scalar_one()
                == 0
            )


class TestTransactionRollsBackPartialPersistence:
    @pytest.fixture
    def scenario(self, database, monkeypatch):
        seed_player(database, 8004)
        original = persistence.persist_contracts

        def fail_after_insert(cursor, *args, **kwargs):
            original(cursor, *args, **kwargs)
            raise RuntimeError("fixture failure")

        monkeypatch.setattr(persistence, "persist_contracts", fail_after_insert)
        return database

    @pytest.fixture
    def failed_session(self):
        return FixtureSession(body=FIXTURE.read_text(encoding="utf-8"))

    @pytest.mark.integration
    def test_transaction_rolls_back_partial_persistence(
        self, scenario, database, failed_session
    ):
        database = scenario
        with pytest.raises(RuntimeError, match="fixture failure"):
            capspace_client.run_contract_sync(
                failed_session,
                dry_run=False,
                first_season=2008,
                last_season=2008,
                workers=1,
            )
        assert count_contract_rows(database)[0:2] == (0, 0)


@pytest.mark.integration
class TestAmbiguousContractMatches:
    @pytest.fixture
    def scenario(self, database):
        seed_player(database, 8005)
        with database.begin() as connection:
            connection.execute(
                text("""INSERT INTO contracts
                    (player_id,signing_team_id,source_id,external_id,
                     start_season,end_season,term_years,total_value_cents)
                    SELECT 8005,900,ds.id,'ambiguous-' || n,2008,2009,7,4690000000
                    FROM data_sources ds CROSS JOIN generate_series(1,2) n
                    WHERE ds.code='capwages'""")
            )
        return ContractPreviewScenario(
            session=FixtureSession(body=FIXTURE.read_text(encoding="utf-8")),
            before=count_contract_rows(database),
        )

    def test_ambiguous_matches_are_preserved_without_season_writes(
        self, scenario, database
    ):
        result = capspace_client.run_contract_sync(
            scenario.session,
            dry_run=False,
            first_season=2008,
            last_season=2009,
            workers=1,
        )
        assert result["reconciliation_conflicts"] == 1
        assert result.get("contracts_created", 0) == 0
        assert count_contract_rows(database)[:2] == scenario.before[:2] == (2, 0)


class TestCurrentContractsComeFromTheRosterNotStats:
    """Current contracts are refreshed for rostered players, with or without stats."""

    @pytest.fixture
    def scenario(self, database):
        seed_player(database, 8101)
        with database.begin() as connection:
            connection.execute(text("DELETE FROM skater_season_stats"))
            connection.execute(
                text(
                    """INSERT INTO player_team_stints
                           (player_id,season_start_year,team_id,roster_status)
                       VALUES (8101,2008,900,'ACTIVE')"""
                )
            )
            connection.execute(
                text(
                    """INSERT INTO players (id,first_name,last_name,primary_position)
                       VALUES (8102,'Not','Rostered','C')"""
                )
            )
            connection.execute(
                text(
                    """INSERT INTO player_external_ids (player_id,source_id,external_id)
                       SELECT 8102,id,'8400000' FROM data_sources WHERE code='nhl'"""
                )
            )
        return FixtureSession(body=FIXTURE.read_text(encoding="utf-8"))

    @pytest.mark.integration
    def test_rostered_player_is_refreshed_each_run_without_duplicates(
        self, scenario, database
    ):
        with pytest.raises(MissingSourceSnapshotError):
            capspace_client.load_current_contract_summary(season=2008)

        first = capspace_client.ingest_current_contracts(
            scenario, season=2008, horizon_years=3, workers=1
        )
        first_counts = count_contract_rows(database)
        first_records = read_raw_rows(database)[2]
        second = capspace_client.ingest_current_contracts(
            scenario, season=2008, horizon_years=3, workers=1
        )

        assert scenario.requests == ["https://cap-space.com/person/nhl:8467514"] * 2
        assert first["candidate_players"] == 1
        assert first["contracts_created"] == 1
        assert first["contract_seasons_created"] == 2
        assert second.get("contracts_created", 0) == 0
        assert second.get("contract_seasons_created", 0) == 0
        assert second["records_skipped"] == 1
        assert count_contract_rows(database) == first_counts
        assert read_raw_rows(database)[2] == first_records
        assert (
            capspace_client.load_current_contract_summary(season=2008)["contracts"] == 1
        )
        with database.connect() as connection:
            seasons = connection.execute(
                text(
                    "SELECT count(*) FROM seasons WHERE start_year BETWEEN 2008 AND 2011"
                )
            ).scalar_one()
        assert seasons == 4


class TestCurrentContractsFailWhenTooManyProfilesFail:
    @pytest.fixture
    def scenario(self, database):
        seed_player(database, 8103)
        with database.begin() as connection:
            connection.execute(
                text(
                    """INSERT INTO player_team_stints
                           (player_id,season_start_year,team_id,roster_status)
                       VALUES (8103,2008,900,'ACTIVE')"""
                )
            )
        return FixtureSession(body="<html>not a CapSpace profile</html>")

    @pytest.mark.integration
    def test_unparseable_profiles_fail_the_stage(self, scenario, database):
        with pytest.raises(ProfileFailureRatioError):
            capspace_client.ingest_current_contracts(
                scenario, season=2008, horizon_years=1, workers=1
            )


# Row-level evidence: every column of every row the CapSpace paths write.

SEEDED_AT = datetime(2000, 1, 1, tzinfo=UTC)
NEW_ROW = {"created_at": "run", "updated_at": "run"}
UPDATED_ROW = {"created_at": "seeded", "updated_at": "run"}
KEPT_ROW = {"created_at": "seeded", "updated_at": "seeded"}

RICH_PAGE = """<article class="contract" data-contract-id="rich-elc">
<h3>Entry Level Contract</h3>
<div>Total Value: $2,000,000.03 | Seasons: 4 | Signing Date: 2008-07-16 | Expiration Status: RFA | Signing Team: Anaheim Ducks | Season</div>
<table>
<tr><th>Season</th><th>Cap Hit</th><th>NHL Salary</th><th>Minors Salary</th><th>Signing Bonus</th><th>Perf. Bonuses</th><th>Clause</th><th>Team</th></tr>
<tr><td>2008-2009</td><td>$900,000</td><td>$800,000</td><td>$70,000</td><td>$95,000</td><td>$250,000</td><td>NTC</td><td></td></tr>
<tr><td>2009-2010</td><td>$910,000</td><td>--- Entry Level Slide ---</td><td>$71,000</td><td>$96,000</td><td></td><td></td><td></td></tr>
<tr><td>2010-2011</td><td>$920,000</td><td>$825,000</td><td></td><td></td><td>$260,000</td><td>M-NTC</td><td>ANA</td></tr>
<tr><td>2011-2012</td><td>$930,000</td><td>$830,000</td><td></td><td></td><td></td><td></td><td></td></tr>
</table>
</article>
<article class="contract">
<div>Total Value: - | Season</div>
<table>
<tr><th>Season</th><th>Cap Hit</th><th>NHL Salary</th><th>Minors Salary</th><th>Signing Bonus</th><th>Perf. Bonuses</th><th>Clause</th><th>Team</th></tr>
<tr><td>2012-2013</td><td>$650,000</td><td></td><td></td><td></td><td></td><td></td><td></td></tr>
</table>
</article>
"""


def raw_season(season, cap_hit, salary, minors, signing, performance, clause, team):
    return {
        "season": season,
        "caphit": cap_hit,
        "nhlsalary": salary,
        "minorssalary": minors,
        "signingbonus": signing,
        "perfbonuses": performance,
        "clause": clause,
        "team": team,
    }


RICH_ROWS = [
    raw_season(
        "2008-2009",
        "$900,000",
        "$800,000",
        "$70,000",
        "$95,000",
        "$250,000",
        "NTC",
        "",
    ),
    raw_season(
        "2009-2010",
        "$910,000",
        "--- Entry Level Slide ---",
        "$71,000",
        "$96,000",
        "",
        "",
        "",
    ),
    raw_season("2010-2011", "$920,000", "$825,000", "", "", "$260,000", "M-NTC", "ANA"),
    raw_season("2011-2012", "$930,000", "$830,000", "", "", "", "", ""),
]
MINIMAL_ROWS = [raw_season("2012-2013", "$650,000", "", "", "", "", "", "")]

RICH_SOURCE_PAYLOAD = {
    "text": "Entry Level Contract Total Value: $2,000,000.03 | Seasons: 4 | Signing Date: 2008-07-16 | Expiration Status: RFA | Signing Team: Anaheim Ducks | Season Season Cap Hit NHL Salary Minors Salary Signing Bonus Perf. Bonuses Clause Team 2008-2009 $900,000 $800,000 $70,000 $95,000 $250,000 NTC 2009-2010 $910,000 --- Entry Level Slide --- $71,000 $96,000 2010-2011 $920,000 $825,000 $260,000 M-NTC ANA 2011-2012 $930,000 $830,000",
    "rows": RICH_ROWS,
}
MINIMAL_SOURCE_PAYLOAD = {
    "text": "Total Value: - | Season Season Cap Hit NHL Salary Minors Salary Signing Bonus Perf. Bonuses Clause Team 2012-2013 $650,000",
    "rows": MINIMAL_ROWS,
}


def parsed_season(
    year,
    cap_hit,
    raw,
    *,
    base=None,
    signing=None,
    performance=None,
    minors=None,
    clause=None,
    team=None,
    slide=False,
):
    return {
        "season_start_year": year,
        "cap_hit_cents": cap_hit,
        "base_salary_cents": base,
        "signing_bonus_cents": signing,
        "performance_bonus_cents": performance,
        "minors_salary_cents": minors,
        "clause": clause,
        "owning_team": team,
        "is_slide": slide,
        "source_payload": raw,
    }


RICH_RECORD_PAYLOAD = {
    "status": "succeeded",
    "error": None,
    "url": "https://cap-space.com/person/nhl:8467514",
    "contracts": [
        {
            "contract_type": "Entry Level Contract",
            "is_entry_level": True,
            "total_value_cents": 200000003,
            "term_years": 4,
            "signed_on": "2008-07-16",
            "signing_team": "Anaheim Ducks",
            "expiry_status": "RFA",
            "external_id": "rich-elc",
            "source_payload": RICH_SOURCE_PAYLOAD,
            "seasons": [
                parsed_season(
                    2008,
                    90000000,
                    RICH_ROWS[0],
                    base=80000000,
                    signing=9500000,
                    performance=25000000,
                    minors=7000000,
                    clause="NTC",
                ),
                parsed_season(
                    2009,
                    91000000,
                    RICH_ROWS[1],
                    signing=9600000,
                    minors=7100000,
                    slide=True,
                ),
                parsed_season(
                    2010,
                    92000000,
                    RICH_ROWS[2],
                    base=82500000,
                    performance=26000000,
                    clause="M-NTC",
                    team="ANA",
                ),
                parsed_season(2011, 93000000, RICH_ROWS[3], base=83000000),
            ],
        },
        {
            "contract_type": None,
            "is_entry_level": False,
            "total_value_cents": None,
            "term_years": 1,
            "signed_on": None,
            "signing_team": None,
            "expiry_status": None,
            "external_id": None,
            "source_payload": MINIMAL_SOURCE_PAYLOAD,
            "seasons": [parsed_season(2012, 65000000, MINIMAL_ROWS[0])],
        },
    ],
}
RICH_RECORD_HASH = "3a5b94862668ef4cbad2f4b44884e30aceb23f41b307ca8e434c943955dbc28e"


def status_record(source, external_key, payload_hash, payload, *, run_id=None):
    return {
        "ingestion_run_id": run_id,
        "source": source,
        "entity_type": f"{source}_player_profile",
        "external_key": external_key,
        "payload_hash": payload_hash,
        "payload": payload,
        "raw_uri": None,
        "status": None,
        "fetched_at": "run",
    }


@dataclass(slots=True, kw_only=True, frozen=True)
class StoredRows:
    """Contract tables keyed by their natural links instead of surrogate ids."""

    contracts: dict[str, dict[str, object]]
    seasons: dict[tuple[str, int], dict[str, object]]
    records: dict[tuple[str, str], dict[str, object]]


def read_clock(engine):
    with engine.connect() as connection:
        return connection.execute(text("SELECT clock_timestamp()")).scalar_one()


def read_run_ids(engine):
    with engine.connect() as connection:
        return (
            connection.execute(text("SELECT id FROM ingestion_runs ORDER BY id"))
            .scalars()
            .all()
        )


def read_raw_rows(engine):
    statements = (
        "SELECT * FROM contracts ORDER BY id",
        "SELECT * FROM contract_seasons ORDER BY id",
        "SELECT * FROM source_records WHERE entity_type <> 'raw_payload' ORDER BY id",
    )
    with engine.connect() as connection:
        return tuple(
            [dict(row) for row in connection.execute(text(statement)).mappings()]
            for statement in statements
        )


def drop_record_identity(records):
    """Source records without the columns that differ from one run to the next."""
    return [
        {
            column: value
            for column, value in row.items()
            if column not in ("id", "ingestion_run_id", "fetched_at")
        }
        for row in records
    ]


def label_timestamps(row, started, finished):
    for column in ("created_at", "updated_at", "fetched_at"):
        value = row.get(column)
        if value == SEEDED_AT:
            row[column] = "seeded"
        elif value is not None and started <= value <= finished:
            row[column] = "run"
    return row


def read_stored_rows(engine, started):
    finished = read_clock(engine)
    with engine.connect() as connection:
        codes = dict(
            connection.execute(text("SELECT id,code FROM data_sources")).tuples().all()
        )
    raw_contracts, raw_seasons, raw_records = read_raw_rows(engine)
    contract_keys = {}
    contracts = {}
    for row in raw_contracts:
        key = row["external_id"]
        contract_keys[row.pop("id")] = key
        row["source"] = codes[row.pop("source_id")]
        contracts[key] = label_timestamps(row, started, finished)
    seasons = {}
    for row in raw_seasons:
        row.pop("id")
        key = (contract_keys[row.pop("contract_id")], row["season_start_year"])
        seasons[key] = label_timestamps(row, started, finished)
    records = {}
    for row in raw_records:
        row.pop("id")
        row["source"] = codes[row.pop("source_id")]
        key = (row["external_key"], row["payload_hash"])
        records[key] = label_timestamps(row, started, finished)
    assert len(contracts) == len(raw_contracts)
    assert len(seasons) == len(raw_seasons)
    assert len(records) == len(raw_records)
    return StoredRows(contracts=contracts, seasons=seasons, records=records)


@pytest.fixture
def rich_player(database) -> Generator[int]:
    """A player whose page covers every contract and season column.

    2008 has one stint team, 2009 two, 2010 a stint team the page overrides,
    and 2012 has no salary cap. 2011 is on the page but was not played.
    """
    seed_player(database, 8201)
    with database.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO teams (id,abbreviation,name) VALUES (901,'ANA','Anaheim Ducks')"
            )
        )
        connection.execute(
            text(
                """INSERT INTO skater_season_stats
                       (player_id,season_start_year,team_id,stat_scope,
                        game_type,source_id,games_played)
                   SELECT 8201,year,NULL,'TOTAL',2,ds.id,50
                     FROM data_sources ds CROSS JOIN (VALUES (2010),(2012)) y(year)
                    WHERE ds.code='nhl'"""
            )
        )
        connection.execute(
            text(
                """INSERT INTO player_team_stints (player_id,season_start_year,team_id)
                   VALUES (8201,2008,900),(8201,2009,900),(8201,2009,901),
                          (8201,2010,900)"""
            )
        )
        salary_cap = connection.execute(
            text("SELECT salary_cap_cents FROM seasons WHERE start_year=2012")
        ).scalar_one()
        connection.execute(
            text("UPDATE seasons SET salary_cap_cents=NULL WHERE start_year=2012")
        )
    try:
        yield 8201
    finally:
        with database.begin() as connection:
            connection.execute(
                text("UPDATE seasons SET salary_cap_cents=:cap WHERE start_year=2012"),
                {"cap": salary_cap},
            )


def apply_page(body, *, force=False):
    return capspace_client.run_contract_sync(
        FixtureSession(body=body),
        dry_run=False,
        first_season=2008,
        last_season=2012,
        workers=1,
        force=force,
    )


RICH_CONTRACT = {
    "player_id": 8201,
    "signing_team_id": 901,
    "source": "capspace",
    "external_id": "rich-elc",
    "signed_on": date(2008, 7, 16),
    "start_season": 2008,
    "end_season": 2011,
    "term_years": 4,
    "contract_type": "Entry Level Contract",
    "expiry_status": "RFA",
    "total_value_cents": 200000003,
    "average_value_cents": 50000000,
    "is_entry_level": True,
    "source_payload": RICH_SOURCE_PAYLOAD,
}
MINIMAL_CONTRACT = {
    "player_id": 8201,
    "signing_team_id": None,
    "source": "capspace",
    "external_id": "capspace:8467514:2012:2012:1",
    "signed_on": None,
    "start_season": 2012,
    "end_season": 2012,
    "term_years": 1,
    "contract_type": None,
    "expiry_status": None,
    "total_value_cents": None,
    "average_value_cents": None,
    "is_entry_level": False,
    "source_payload": MINIMAL_SOURCE_PAYLOAD,
}
RICH_SEASON_2008 = {
    "season_start_year": 2008,
    "owning_team_id": 900,
    "base_salary_cents": 80000000,
    "signing_bonus_cents": 9500000,
    "performance_bonus_cents": 25000000,
    "total_cash_cents": 89500000,
    "cap_hit_cents": 90000000,
    "cap_percentage": Decimal("0.01587302"),
    "is_slide": False,
    "clauses": {
        "clause": "NTC",
        "minors_salary_cents": 7000000,
        "source": "capspace",
    },
}
RICH_SEASON_2009 = {
    "season_start_year": 2009,
    "owning_team_id": None,
    "base_salary_cents": None,
    "signing_bonus_cents": 9600000,
    "performance_bonus_cents": None,
    "total_cash_cents": None,
    "cap_hit_cents": 91000000,
    "cap_percentage": Decimal("0.01602113"),
    "is_slide": True,
    "clauses": {"clause": None, "minors_salary_cents": 7100000, "source": "capspace"},
}
RICH_SEASON_2010 = {
    "season_start_year": 2010,
    "owning_team_id": 901,
    "base_salary_cents": 82500000,
    "signing_bonus_cents": None,
    "performance_bonus_cents": 26000000,
    "total_cash_cents": 82500000,
    "cap_hit_cents": 92000000,
    "cap_percentage": Decimal("0.01548822"),
    "is_slide": False,
    "clauses": {"clause": "M-NTC", "minors_salary_cents": None, "source": "capspace"},
}
MINIMAL_SEASON_2012 = {
    "season_start_year": 2012,
    "owning_team_id": None,
    "base_salary_cents": None,
    "signing_bonus_cents": None,
    "performance_bonus_cents": None,
    "total_cash_cents": None,
    "cap_hit_cents": 65000000,
    "cap_percentage": None,
    "is_slide": False,
    "clauses": {"clause": None, "minors_salary_cents": None, "source": "capspace"},
}
MINIMAL_ID = "capspace:8467514:2012:2012:1"


@pytest.mark.integration
class TestFreshApplyWritesEveryColumn:
    def test_rows_match_the_page(self, rich_player, database):
        started = read_clock(database)

        apply_page(RICH_PAGE)

        stored = read_stored_rows(database, started)
        assert stored.contracts == {
            "rich-elc": RICH_CONTRACT | NEW_ROW,
            MINIMAL_ID: MINIMAL_CONTRACT | NEW_ROW,
        }
        assert stored.seasons == {
            ("rich-elc", 2008): RICH_SEASON_2008 | NEW_ROW,
            ("rich-elc", 2009): RICH_SEASON_2009 | NEW_ROW,
            ("rich-elc", 2010): RICH_SEASON_2010 | NEW_ROW,
            (MINIMAL_ID, 2012): MINIMAL_SEASON_2012 | NEW_ROW,
        }
        assert stored.records == {
            ("8467514", RICH_RECORD_HASH): status_record(
                "capspace", "8467514", RICH_RECORD_HASH, RICH_RECORD_PAYLOAD
            )
        }


@pytest.mark.integration
class TestForcedApplyFillsEveryEmptyColumn:
    @pytest.fixture
    def empty_rows(self, rich_player, database):
        with database.begin() as connection:
            contract_id = connection.execute(
                text(
                    """INSERT INTO contracts
                           (player_id,source_id,external_id,start_season,end_season,
                            term_years,created_at,updated_at)
                       SELECT 8201,id,'rich-elc',2008,2011,4,:at,:at
                         FROM data_sources WHERE code='capspace'
                    RETURNING id"""
                ),
                {"at": SEEDED_AT},
            ).scalar_one()
            connection.execute(
                text(
                    """INSERT INTO contract_seasons
                           (contract_id,season_start_year,cap_hit_cents,
                            created_at,updated_at)
                       VALUES (:c,2008,90000000,:at,:at),(:c,2009,91000000,:at,:at)"""
                ),
                {"c": contract_id, "at": SEEDED_AT},
            )

    def test_stored_nulls_take_the_page_values(self, empty_rows, database):
        started = read_clock(database)

        apply_page(RICH_PAGE, force=True)

        stored = read_stored_rows(database, started)
        assert stored.contracts == {
            "rich-elc": RICH_CONTRACT | UPDATED_ROW,
            MINIMAL_ID: MINIMAL_CONTRACT | NEW_ROW,
        }
        assert stored.seasons == {
            ("rich-elc", 2008): RICH_SEASON_2008 | UPDATED_ROW,
            ("rich-elc", 2009): RICH_SEASON_2009 | UPDATED_ROW,
            ("rich-elc", 2010): RICH_SEASON_2010 | NEW_ROW,
            (MINIMAL_ID, 2012): MINIMAL_SEASON_2012 | NEW_ROW,
        }

    def test_forced_dry_run_leaves_every_row_identical(self, empty_rows, database):
        before = read_raw_rows(database)

        preview = capspace_client.run_contract_sync(
            FixtureSession(body=RICH_PAGE),
            dry_run=True,
            first_season=2008,
            last_season=2012,
            workers=1,
            force=True,
        )

        assert preview["contracts_matched"] == 1
        assert preview["contracts_created"] == 1
        assert read_raw_rows(database) == before


KEPT_CONTRACT = {
    "player_id": 8201,
    "signing_team_id": 901,
    "source": "capwages",
    "external_id": "trusted",
    "signed_on": date(2007, 1, 2),
    "start_season": 2008,
    "end_season": 2011,
    "term_years": 4,
    "contract_type": "Trusted Type",
    "expiry_status": "UFA",
    "total_value_cents": 200000003,
    "average_value_cents": 123,
    "is_entry_level": False,
    "source_payload": {"kept": True},
}
KEPT_MINIMAL_CONTRACT = {
    "player_id": 8201,
    "signing_team_id": 900,
    "source": "capwages",
    "external_id": "trusted-minimal",
    "signed_on": date(2012, 3, 4),
    "start_season": 2012,
    "end_season": 2012,
    "term_years": 1,
    "contract_type": "Trusted Minimal",
    "expiry_status": "UFA",
    "total_value_cents": 777,
    "average_value_cents": 111,
    "is_entry_level": True,
    "source_payload": {"kept": "minimal"},
}


def kept_season(year, cap_hit, *, slide):
    return {
        "season_start_year": year,
        "owning_team_id": 901,
        "base_salary_cents": 1,
        "signing_bonus_cents": 2,
        "performance_bonus_cents": 3,
        "total_cash_cents": 4,
        "cap_hit_cents": cap_hit,
        "cap_percentage": Decimal("0.50000000"),
        "is_slide": slide,
        "clauses": {"kept": year},
    }


@pytest.mark.integration
class TestForcedApplyKeepsEveryStoredValue:
    @pytest.fixture
    def trusted_rows(self, rich_player, database):
        """Both contracts match by player and years, not by source identity."""
        with database.begin() as connection:
            for contract in (KEPT_CONTRACT, KEPT_MINIMAL_CONTRACT):
                connection.execute(
                    text(
                        """INSERT INTO contracts
                               (player_id,signing_team_id,source_id,external_id,
                                signed_on,start_season,end_season,term_years,
                                contract_type,expiry_status,total_value_cents,
                                average_value_cents,is_entry_level,source_payload,
                                created_at,updated_at)
                           SELECT :player_id,:signing_team_id,id,:external_id,
                                  :signed_on,:start_season,:end_season,:term_years,
                                  :contract_type,:expiry_status,:total_value_cents,
                                  :average_value_cents,:is_entry_level,
                                  CAST(:payload AS jsonb),:at,:at
                             FROM data_sources WHERE code=:source"""
                    ),
                    contract
                    | {
                        "payload": json.dumps(contract["source_payload"]),
                        "at": SEEDED_AT,
                    },
                )
            for external_id, season in (
                ("trusted", kept_season(2008, 90000000, slide=True)),
                ("trusted", kept_season(2009, 91000000, slide=False)),
                ("trusted-minimal", kept_season(2012, 65000000, slide=False)),
            ):
                connection.execute(
                    text(
                        """INSERT INTO contract_seasons
                               (contract_id,season_start_year,owning_team_id,
                                base_salary_cents,signing_bonus_cents,
                                performance_bonus_cents,total_cash_cents,
                                cap_hit_cents,cap_percentage,is_slide,clauses,
                                created_at,updated_at)
                           SELECT id,:season_start_year,:owning_team_id,
                                  :base_salary_cents,:signing_bonus_cents,
                                  :performance_bonus_cents,:total_cash_cents,
                                  :cap_hit_cents,:cap_percentage,:is_slide,
                                  CAST(:stored_clauses AS jsonb),:at,:at
                             FROM contracts WHERE external_id=:external_id"""
                    ),
                    season
                    | {
                        "stored_clauses": json.dumps(season["clauses"]),
                        "external_id": external_id,
                        "at": SEEDED_AT,
                    },
                )

    def test_stored_values_survive_and_only_missing_rows_are_added(
        self, trusted_rows, database
    ):
        started = read_clock(database)

        apply_page(RICH_PAGE, force=True)

        stored = read_stored_rows(database, started)
        assert stored.contracts == {
            # An Entry Level page turns the flag on; other pages never turn it off.
            "trusted": KEPT_CONTRACT | UPDATED_ROW | {"is_entry_level": True},
            "trusted-minimal": KEPT_MINIMAL_CONTRACT | KEPT_ROW,
        }
        assert stored.seasons == {
            # Nothing to fill and already a slide, so the row is left as it was.
            ("trusted", 2008): kept_season(2008, 90000000, slide=True) | KEPT_ROW,
            ("trusted", 2009): kept_season(2009, 91000000, slide=True) | UPDATED_ROW,
            ("trusted", 2010): RICH_SEASON_2010 | NEW_ROW,
            ("trusted-minimal", 2012): kept_season(2012, 65000000, slide=False)
            | KEPT_ROW,
        }

    def test_values_emptied_on_the_second_contract_are_filled_on_its_rows(
        self, trusted_rows, database
    ):
        with database.begin() as connection:
            connection.execute(
                text(
                    """UPDATE contracts SET source_payload='{}'::jsonb
                        WHERE external_id='trusted-minimal'"""
                )
            )
            connection.execute(
                text(
                    """UPDATE contract_seasons SET clauses='{}'::jsonb
                        WHERE season_start_year=2012"""
                )
            )
        started = read_clock(database)

        apply_page(RICH_PAGE, force=True)

        stored = read_stored_rows(database, started)
        assert stored.contracts["trusted-minimal"] == (
            KEPT_MINIMAL_CONTRACT
            | UPDATED_ROW
            | {"source_payload": MINIMAL_SOURCE_PAYLOAD}
        )
        assert stored.seasons["trusted-minimal", 2012] == (
            kept_season(2012, 65000000, slide=False)
            | UPDATED_ROW
            | {"clauses": MINIMAL_SEASON_2012["clauses"]}
        )
        assert stored.contracts["trusted"]["source_payload"] == {"kept": True}
        assert stored.seasons["trusted", 2008]["clauses"] == {"kept": 2008}
        assert stored.seasons["trusted", 2009]["clauses"] == {"kept": 2009}


def drop_update_times(rows):
    return [
        {column: value for column, value in row.items() if column != "updated_at"}
        for row in rows
    ]


@pytest.mark.integration
class TestRerunLeavesRowsUnchanged:
    @pytest.fixture
    def applied_rows(self, rich_player, database):
        apply_page(RICH_PAGE)
        return read_raw_rows(database)

    def test_rerun_without_force_changes_nothing(self, applied_rows, database):
        apply_page(RICH_PAGE)

        assert read_raw_rows(database) == applied_rows

    def test_forced_rerun_leaves_every_row_identical(self, applied_rows, database):
        apply_page(RICH_PAGE, force=True)

        assert read_raw_rows(database) == applied_rows

    def test_changed_page_adds_a_source_record_and_keeps_stored_values(
        self, applied_rows, database
    ):
        apply_page(RICH_PAGE.replace("M-NTC", "NMC"), force=True)

        contracts, seasons, records = read_raw_rows(database)
        assert contracts == applied_rows[0]
        assert seasons == applied_rows[1]
        assert len(records) == 2
        assert records[0] == applied_rows[2][0]
        clauses = [
            row["clause"] for row in records[1]["payload"]["contracts"][0]["seasons"]
        ]
        assert clauses == ["NTC", None, "NMC", None]


RICH_CONTRACT_ROW = "contracts WHERE external_id='rich-elc'"


def rich_season_row(year):
    return f"""contract_seasons WHERE season_start_year={year} AND contract_id=(
        SELECT id FROM contracts WHERE external_id='rich-elc')"""


EMPTIED_VALUES = [
    *(
        pytest.param("contracts", RICH_CONTRACT_ROW, assignment, id=assignment)
        for assignment in (
            "signed_on=NULL",
            "signing_team_id=NULL",
            "contract_type=NULL",
            "expiry_status=NULL",
            "total_value_cents=NULL",
            "average_value_cents=NULL",
            "is_entry_level=false",
            "source_payload='{}'::jsonb",
        )
    ),
    *(
        pytest.param(
            "contract_seasons", rich_season_row(2008), assignment, id=assignment
        )
        for assignment in (
            "owning_team_id=NULL",
            "base_salary_cents=NULL",
            "signing_bonus_cents=NULL",
            "performance_bonus_cents=NULL",
            "total_cash_cents=NULL",
            "cap_percentage=NULL",
            "clauses='{}'::jsonb",
        )
    ),
    pytest.param(
        "contract_seasons", rich_season_row(2009), "is_slide=false", id="is_slide"
    ),
]


@pytest.mark.integration
class TestForcedRerunMovesOnlyTheFilledRowsUpdateTime:
    @pytest.mark.parametrize(("table", "target", "assignment"), EMPTIED_VALUES)
    def test_one_empty_value_moves_one_row(
        self, rich_player, database, table, target, assignment
    ):
        apply_page(RICH_PAGE)
        applied = read_raw_rows(database)
        with database.begin() as connection:
            emptied = connection.execute(
                text(
                    f"UPDATE {table} SET {assignment} WHERE id=(SELECT id FROM {target}) RETURNING id"
                )
            ).scalar_one()

        apply_page(RICH_PAGE, force=True)

        after = read_raw_rows(database)
        for position, name in enumerate(("contracts", "contract_seasons")):
            rows, before_rows = after[position], applied[position]
            assert drop_update_times(rows) == drop_update_times(before_rows)
            assert [
                row["id"]
                for row, before in zip(rows, before_rows, strict=True)
                if row["updated_at"] > before["updated_at"]
            ] == ([emptied] if name == table else [])


@pytest.mark.integration
class TestRunIdDoesNotOutliveATrackedRun:
    @pytest.fixture
    def player(self, database):
        seed_player(database, 8103)
        with database.begin() as connection:
            connection.execute(
                text(
                    """INSERT INTO player_team_stints
                           (player_id,season_start_year,team_id,roster_status)
                       VALUES (8103,2008,900,'ACTIVE')"""
                )
            )

    @pytest.mark.parametrize(
        ("body", "raises"),
        [
            pytest.param(RICH_PAGE, nullcontext(), id="succeeded"),
            pytest.param(
                "<html>not a CapSpace profile</html>",
                pytest.raises(ProfileFailureRatioError),
                id="raised",
            ),
        ],
    )
    def test_a_later_untracked_write_has_no_run_id(
        self, player, database, body, raises
    ):
        with raises:
            capspace_client.ingest_current_contracts(
                FixtureSession(body=body), season=2008, horizon_years=1, workers=1
            )
        assert current_run_id.get() is None
        _, _, tracked = read_raw_rows(database)

        apply_page(season_page("untracked", 2008), force=True)

        _, _, records = read_raw_rows(database)
        (run_id,) = read_run_ids(database)
        assert [row["ingestion_run_id"] for row in records] == [run_id, None]
        assert len(tracked) == 1


def datsyuk_season(year, cents, percentage):
    return {
        "season_start_year": year,
        "owning_team_id": None,
        "base_salary_cents": cents,
        "signing_bonus_cents": 0,
        "performance_bonus_cents": 0,
        "total_cash_cents": cents,
        "cap_hit_cents": cents,
        "cap_percentage": Decimal(percentage),
        "is_slide": False,
        "clauses": {
            "clause": "NMC",
            "minors_salary_cents": cents,
            "source": "capspace",
        },
    } | NEW_ROW


def datsyuk_source_payload(money):
    seasons = f"{money} {money} {money} {money} $0 $0 NMC"
    return {
        "text": "Standard Contract Total Value: $46,900,000 | Seasons: 7 | Signing Date: 2007-04-06 | Expiration Status: UFA | Signing Team: Detroit Red Wings | Season Season Cap Hit AAV NHL Salary Minors Salary Signing Bonus Perf. Bonuses Clause "
        f"2008-2009 {seasons} 2009-2010 {seasons}",
        "rows": [
            {
                "season": season,
                "caphit": money,
                "aav": money,
                "nhlsalary": money,
                "minorssalary": money,
                "signingbonus": "$0",
                "perfbonuses": "$0",
                "clause": "NMC",
            }
            for season in ("2008-2009", "2009-2010")
        ],
    }


def datsyuk_contract(player_id, nhl_id, money):
    return {
        "player_id": player_id,
        "signing_team_id": 900,
        "source": "capspace",
        "external_id": f"contract-{nhl_id}",
        "signed_on": date(2007, 4, 6),
        "start_season": 2008,
        "end_season": 2009,
        "term_years": 7,
        "contract_type": "Standard Contract",
        "expiry_status": "UFA",
        "total_value_cents": 4_690_000_000,
        "average_value_cents": 670_000_000,
        "is_entry_level": False,
        "source_payload": datsyuk_source_payload(money),
    } | NEW_ROW


def datsyuk_record(nhl_id, money, cents, payload_hash, *, run_id):
    source_payload = datsyuk_source_payload(money)
    payload = {
        "status": "succeeded",
        "error": None,
        "url": f"https://cap-space.com/person/nhl:{nhl_id}",
        "contracts": [
            {
                "contract_type": "Standard Contract",
                "is_entry_level": False,
                "total_value_cents": 4_690_000_000,
                "term_years": 7,
                "signed_on": "2007-04-06",
                "signing_team": "Detroit Red Wings",
                "expiry_status": "UFA",
                "external_id": f"contract-{nhl_id}",
                "source_payload": source_payload,
                "seasons": [
                    parsed_season(
                        year,
                        cents,
                        raw,
                        base=cents,
                        signing=0,
                        performance=0,
                        minors=cents,
                        clause="NMC",
                    )
                    for year, raw in zip(
                        (2008, 2009), source_payload["rows"], strict=True
                    )
                ],
            }
        ],
    }
    return status_record("capspace", nhl_id, payload_hash, payload, run_id=run_id)


@dataclass(slots=True, kw_only=True, frozen=True)
class PageByPlayerSession:
    pages: Mapping[str, SavedResponse]

    def get(self, url: str, *, timeout: float) -> SavedResponse:
        return self.pages[url.rsplit(":", 1)[-1]]


def saved_page(nhl_id, body, *, status=200):
    return SavedResponse(
        status_code=status,
        headers={},
        text=body,
        url=f"https://cap-space.com/person/nhl:{nhl_id}",
    )


@pytest.fixture
def contract_batch(database, disposable_database_url) -> Generator[None]:
    settings = DatabaseSettings(
        environment=AppEnvironment.DEV, database_url=disposable_database_url
    )
    with open_contract_scenario(settings, HistoricalFixtureSession(body="")):
        yield


HISTORICAL_PLAYERS = (
    (10001, "8100001", "$6,700,000", 670_000_000, ("0.11816578", "0.11795775")),
    (10002, "8100002", "$6,800,000", 680_000_000, ("0.11992945", "0.11971831")),
    (10003, "8100003", "$6,900,000", 690_000_000, ("0.12169312", "0.12147887")),
)
HISTORICAL_HASHES = {
    "8100001": "4c4cf2d547997fdce5eb4fb547e39eb2694f158aab4cb640a934771732602c28",
    "8100002": "19b5ab6e7109501ab5b98a1740c27e6de792d4f3c87146505560805dc5048607",
    "8100003": "2ab643e597ef049b812141e7057ed559582e27b43684ef26671125a514eb9389",
}


@pytest.mark.integration
class TestHistoricalRunWritesEveryColumnForEachPlayer:
    @pytest.fixture
    def session(self, contract_batch):
        body = FIXTURE.read_text(encoding="utf-8")
        return PageByPlayerSession(
            pages={
                nhl_id: saved_page(
                    nhl_id,
                    body.replace("8467514", nhl_id)
                    .replace("datsyuk-2007", f"contract-{nhl_id}")
                    .replace("$6,700,000", money),
                )
                for _, nhl_id, money, _, _ in HISTORICAL_PLAYERS
            }
        )

    def test_each_players_rows_stay_linked_across_batches(self, session, database):
        started = read_clock(database)

        capspace_client.ingest_historical_contracts(
            session,
            first_season=2008,
            last_season=2009,
            limit=3,
            batch_size=2,
            workers=1,
        )

        stored = read_stored_rows(database, started)
        [run_id] = read_run_ids(database)
        assert stored.contracts == {
            f"contract-{nhl_id}": datsyuk_contract(player_id, nhl_id, money)
            for player_id, nhl_id, money, _, _ in HISTORICAL_PLAYERS
        }
        assert stored.seasons == {
            (f"contract-{nhl_id}", year): datsyuk_season(year, cents, percentage)
            for _, nhl_id, _, cents, percentages in HISTORICAL_PLAYERS
            for year, percentage in zip((2008, 2009), percentages, strict=True)
        }
        assert stored.records == {
            (nhl_id, HISTORICAL_HASHES[nhl_id]): datsyuk_record(
                nhl_id, money, cents, HISTORICAL_HASHES[nhl_id], run_id=run_id
            )
            for _, nhl_id, money, cents, _ in HISTORICAL_PLAYERS
        }


@pytest.mark.integration
class TestUnsuccessfulProfilesLeaveOnlyStatusRecords:
    @pytest.fixture
    def session(self, contract_batch, database):
        with database.begin() as connection:
            connection.execute(
                text(
                    "UPDATE player_external_ids SET external_id='' WHERE player_id=10001"
                )
            )
        return PageByPlayerSession(
            pages={
                "8100002": saved_page("8100002", "missing", status=404),
                "8100003": saved_page("8100003", "<html>not a profile</html>"),
            }
        )

    def test_each_outcome_is_recorded_without_contract_rows(self, session, database):
        started = read_clock(database)

        capspace_client.ingest_historical_contracts(
            session, first_season=2008, last_season=2009, limit=3, workers=1
        )

        stored = read_stored_rows(database, started)
        [run_id] = read_run_ids(database)
        assert stored.contracts == {}
        assert stored.seasons == {}
        assert stored.records == {
            (
                "10001",
                "33c9551252d954c9af893ebd7729ab0343a662b0c1ce70ba3705d8ccc54fe7ea",
            ): status_record(
                "capspace",
                "10001",
                "33c9551252d954c9af893ebd7729ab0343a662b0c1ce70ba3705d8ccc54fe7ea",
                {"status": "no_nhl_id"},
                run_id=run_id,
            ),
            (
                "8100002",
                "cc7f7ec192620bf40002f31320b70219e67099d3fe4356aa11a41c841f3a4417",
            ): status_record(
                "capspace",
                "8100002",
                "cc7f7ec192620bf40002f31320b70219e67099d3fe4356aa11a41c841f3a4417",
                {
                    "status": "not_found",
                    "error": None,
                    "url": "https://cap-space.com/person/nhl:8100002",
                    "contracts": [],
                },
                run_id=run_id,
            ),
            (
                "8100003",
                "d8c022f128f9a637043f81699cbe44f223000be7fbf9a7ef2dd6c0772bc5a2d9",
            ): status_record(
                "capspace",
                "8100003",
                "d8c022f128f9a637043f81699cbe44f223000be7fbf9a7ef2dd6c0772bc5a2d9",
                {
                    "status": "parse_failed",
                    "error": "CapSpace contract source: unrecognized",
                    "url": "https://cap-space.com/person/nhl:8100003",
                    "contracts": [],
                },
                run_id=run_id,
            ),
        }

    def test_a_reloading_run_adds_its_own_records_and_keeps_the_first_runs(
        self, session, database
    ):
        def ingest():
            capspace_client.ingest_historical_contracts(
                session, first_season=2008, last_season=2009, limit=3, workers=1
            )
            return read_raw_rows(database)[2]

        first_records = ingest()
        with force_reload(True):
            records = ingest()

        first_run, second_run = read_run_ids(database)
        assert first_run != second_run
        assert records[:3] == first_records
        assert drop_record_identity(records[3:]) == drop_record_identity(first_records)
        assert [row["ingestion_run_id"] for row in records] == [first_run] * 3 + [
            second_run
        ] * 3


@pytest.mark.integration
class TestRepositoryBatchWritesSourceAndEmptyPayload:
    """A CapWages result without a source snapshot, through the repository port."""

    @pytest.fixture
    def batch(self, database):
        seed_player(database, 8202)
        candidate = Candidate(
            player_id=8202,
            first_name="Pavel",
            last_name="Datsyuk",
            nhl_id="8467514",
            missing_seasons=(2008,),
        )
        contract = ParsedContract(
            contract_type=None,
            is_entry_level=False,
            total_value_cents=501,
            term_years=2,
            signed_on=None,
            signing_team="det",
            expiry_status=None,
            seasons=(ContractSeason(season_start_year=2008, cap_hit_cents=567),),
        )
        return candidate, build_parsed_profile(
            candidate=candidate,
            url="https://capwages.com/players/pavel-datsyuk",
            contracts=(contract,),
            source_code=ProfileSource.CAPWAGES,
        )

    def persist(self, batch):
        candidate, result = batch
        with persistence.open_contract_repository() as repository:
            repository.persist_batch(
                (candidate,),
                (result,),
                HistoricalContractOptions(first_season=2008, last_season=2008),
                dry_run=False,
            )

    def test_rows_carry_the_source_and_an_empty_payload(self, batch, database):
        started = read_clock(database)

        self.persist(batch)
        self.persist(batch)

        stored = read_stored_rows(database, started)
        key = "capwages:8467514:2008:2008:0"
        assert stored.contracts == {
            key: {
                "player_id": 8202,
                "signing_team_id": 900,
                "source": "capwages",
                "external_id": key,
                "signed_on": None,
                "start_season": 2008,
                "end_season": 2008,
                "term_years": 2,
                "contract_type": None,
                "expiry_status": None,
                "total_value_cents": 501,
                "average_value_cents": 250,
                "is_entry_level": False,
                "source_payload": {},
            }
            | NEW_ROW
        }
        assert stored.seasons == {
            (key, 2008): {
                "season_start_year": 2008,
                "owning_team_id": None,
                "base_salary_cents": None,
                "signing_bonus_cents": None,
                "performance_bonus_cents": None,
                "total_cash_cents": None,
                "cap_hit_cents": 567,
                "cap_percentage": Decimal("0.00000010"),
                "is_slide": False,
                "clauses": {
                    "clause": None,
                    "minors_salary_cents": None,
                    "source": "capwages",
                },
            }
            | NEW_ROW
        }
        assert stored.records == {
            (
                "8467514",
                "6ca7aa09055b55a824bdd9e2944022eb31c527d93727cb3310e75aaa58c6fb56",
            ): status_record(
                "capwages",
                "8467514",
                "6ca7aa09055b55a824bdd9e2944022eb31c527d93727cb3310e75aaa58c6fb56",
                {
                    "status": "succeeded",
                    "error": None,
                    "url": "https://capwages.com/players/pavel-datsyuk",
                    "contracts": [
                        {
                            "contract_type": None,
                            "is_entry_level": False,
                            "total_value_cents": 501,
                            "term_years": 2,
                            "signed_on": None,
                            "signing_team": "det",
                            "expiry_status": None,
                            "external_id": None,
                            "source_payload": None,
                            "seasons": [parsed_season(2008, 567, None)],
                        }
                    ],
                },
            )
        }


# Row selection: which rows the CapSpace paths write, and which they leave alone.


def season_page(contract_id, *years):
    rows = "".join(
        f"<tr><td>{year}-{year + 1}</td><td>$900,000</td></tr>" for year in years
    )
    return (
        f'<article class="contract" data-contract-id="{contract_id}">'
        "<h3>Standard Contract</h3><div>Total Value: - | Season</div>"
        f"<table><tr><th>Season</th><th>Cap Hit</th></tr>{rows}</table></article>"
    )


def add_player(connection, player_id, *, nhl_id=None, capwages_id=None):
    connection.execute(
        text("INSERT INTO players (id,first_name,last_name) VALUES (:p,'Other',:n)"),
        {"p": player_id, "n": str(player_id)},
    )
    for code, external_id in (("nhl", nhl_id), ("capwages", capwages_id)):
        if external_id is not None:
            add_external_id(connection, player_id, code, external_id)


def add_external_id(connection, player_id, code, external_id):
    connection.execute(
        text(
            """INSERT INTO player_external_ids (player_id,source_id,external_id)
               SELECT :p,id,:e FROM data_sources WHERE code=:code"""
        ),
        {"p": player_id, "e": external_id, "code": code},
    )


def add_skater_season(connection, player_id, year, *, game_type=2, games=10):
    connection.execute(
        text(
            """INSERT INTO skater_season_stats
                   (player_id,season_start_year,stat_scope,game_type,source_id,
                    games_played)
               SELECT :p,:y,'TOTAL',:t,id,:g FROM data_sources WHERE code='nhl'"""
        ),
        {"p": player_id, "y": year, "t": game_type, "g": games},
    )


def add_goalie_season(connection, player_id, year, *, game_type=2, games=10):
    connection.execute(
        text(
            """INSERT INTO goalie_season_stats
                   (player_id,season_start_year,stat_scope,game_type,source_id,
                    games_played)
               SELECT :p,:y,'TOTAL',:t,id,:g FROM data_sources WHERE code='nhl'"""
        ),
        {"p": player_id, "y": year, "t": game_type, "g": games},
    )


def add_contract(
    connection,
    player_id,
    external_id,
    *,
    start=2008,
    end=2011,
    term=4,
    source="capspace",
    seasons=(),
):
    """Insert a stored contract with empty nullable columns and seeded times."""
    contract_id = connection.execute(
        text(
            """INSERT INTO contracts
                   (player_id,source_id,external_id,start_season,end_season,
                    term_years,created_at,updated_at)
               SELECT :p,id,:e,:start,:end,:term,:at,:at
                 FROM data_sources WHERE code=:source
            RETURNING id"""
        ),
        {
            "p": player_id,
            "e": external_id,
            "start": start,
            "end": end,
            "term": term,
            "source": source,
            "at": SEEDED_AT,
        },
    ).scalar_one()
    for year, cap_hit in seasons:
        connection.execute(
            text(
                """INSERT INTO contract_seasons
                       (contract_id,season_start_year,cap_hit_cents,
                        created_at,updated_at)
                   VALUES (:c,:y,:cap,:at,:at)"""
            ),
            {"c": contract_id, "y": year, "cap": cap_hit, "at": SEEDED_AT},
        )
    return contract_id


def rows_of_contract(database, contract_id):
    contracts, seasons, _ = read_raw_rows(database)
    return (
        [row for row in contracts if row["id"] == contract_id],
        [row for row in seasons if row["contract_id"] == contract_id],
    )


@pytest.mark.integration
class TestZeroSalaryCapAndAmbiguousStints:
    @pytest.fixture
    def zero_cap_and_noisy_stints(self, rich_player, database):
        """A repeated stint for the player and another player's stints."""
        with database.begin() as connection:
            connection.execute(
                text("UPDATE seasons SET salary_cap_cents=0 WHERE start_year=2012")
            )
            add_player(connection, 8300)
            connection.execute(
                text(
                    """INSERT INTO player_team_stints
                           (player_id,season_start_year,team_id,joined_on)
                       VALUES (8201,2008,900,'2008-10-01'),
                              (8300,2008,901,NULL),(8300,2012,901,NULL)"""
                )
            )

    def test_owning_team_and_cap_percentage(self, zero_cap_and_noisy_stints, database):
        started = read_clock(database)

        apply_page(RICH_PAGE)

        stored = read_stored_rows(database, started)
        assert stored.seasons == {
            ("rich-elc", 2008): RICH_SEASON_2008 | NEW_ROW,
            ("rich-elc", 2009): RICH_SEASON_2009 | NEW_ROW,
            ("rich-elc", 2010): RICH_SEASON_2010 | NEW_ROW,
            (MINIMAL_ID, 2012): MINIMAL_SEASON_2012 | NEW_ROW,
        }


@pytest.mark.integration
class TestOnlyPlayedRegularSeasonsAreWritten:
    @pytest.fixture
    def session(self, database):
        """8401 has one skater and one goalie season that count.

        8402 played only after the requested range.
        """
        with database.begin() as connection:
            add_player(connection, 8401, nhl_id="8400001")
            add_skater_season(connection, 8401, 2006)
            add_skater_season(connection, 8401, 2007)
            add_goalie_season(connection, 8401, 2007)
            add_skater_season(connection, 8401, 2008)
            add_goalie_season(connection, 8401, 2009)
            add_skater_season(connection, 8401, 2010, game_type=3)
            add_goalie_season(connection, 8401, 2011, game_type=3)
            add_skater_season(connection, 8401, 2012, games=0)
            add_goalie_season(connection, 8401, 2013, games=0)
            add_player(connection, 8402, nhl_id="8400002")
            add_skater_season(connection, 8402, 2017)
            add_goalie_season(connection, 8402, 2017)
            add_goalie_season(connection, 8402, 2018)
        return FixtureSession(
            body=season_page("played", *range(2006, 2014))
            + season_page("unplayed", 2014, 2015)
        )

    def test_contracts_and_seasons_follow_played_games(self, session, database):
        capspace_client.run_contract_sync(
            session, dry_run=False, first_season=2008, last_season=2016, workers=1
        )

        contracts, seasons, records = read_raw_rows(database)
        assert [row["external_id"] for row in contracts] == ["played"]
        assert sorted(row["season_start_year"] for row in seasons) == [2008, 2009]
        assert session.requests == ["https://cap-space.com/person/nhl:8400001"]
        assert [row["external_key"] for row in records] == ["8400001"]


@pytest.mark.integration
class TestContractMatchSkipsNearMisses:
    @pytest.fixture
    def decoys(self, rich_player, database):
        """Each decoy differs from the page's first contract in one match field."""
        with database.begin() as connection:
            add_player(connection, 8300)
            add_contract(connection, 8201, "other-term", term=5)
            add_contract(connection, 8201, "other-start", start=2009)
            add_contract(connection, 8201, "other-end", end=2010)
            add_contract(connection, 8300, "other-player")
            add_contract(
                connection,
                8201,
                "rich-elc",
                start=2005,
                end=2005,
                term=1,
                source="capwages",
            )
        return read_raw_rows(database)[0]

    def test_a_new_contract_is_created_beside_the_decoys(self, decoys, database):
        apply_page(RICH_PAGE)

        contracts, seasons, _ = read_raw_rows(database)
        assert contracts[: len(decoys)] == decoys
        created = {row["external_id"]: row for row in contracts[len(decoys) :]}
        assert sorted(created) == sorted(["rich-elc", MINIMAL_ID])
        assert sorted(
            (row["contract_id"], row["season_start_year"]) for row in seasons
        ) == sorted(
            [(created["rich-elc"]["id"], year) for year in (2008, 2009, 2010)]
            + [(created[MINIMAL_ID]["id"], 2012)]
        )


@pytest.mark.integration
class TestOtherContractsAreNotTouched:
    @pytest.fixture
    def stored_contracts(self, rich_player, database):
        """Another player's contract is stored first, with the same seasons."""
        with database.begin() as connection:
            add_player(connection, 8300)
            other = add_contract(
                connection,
                8300,
                "other",
                term=9,
                seasons=(
                    (2008, 90000000),
                    (2009, 91000000),
                    (2010, 92000000),
                    (2012, 65000000),
                ),
            )
            own = add_contract(
                connection, 8201, "rich-elc", seasons=((2009, 91000000),)
            )
        return other, own, rows_of_contract(database, other)

    def test_forced_apply_updates_only_the_matched_contract(
        self, stored_contracts, database
    ):
        other, own, before = stored_contracts

        apply_page(RICH_PAGE, force=True)

        assert rows_of_contract(database, other) == before
        seasons = rows_of_contract(database, own)[1]
        assert sorted(row["season_start_year"] for row in seasons) == [
            2008,
            2009,
            2010,
        ]

    def test_gap_fill_counts_only_the_players_own_seasons(
        self, stored_contracts, database
    ):
        other, own, before = stored_contracts
        stored_season = rows_of_contract(database, own)[1]

        apply_page(RICH_PAGE)

        assert rows_of_contract(database, other) == before
        seasons = {
            row["season_start_year"]: row for row in rows_of_contract(database, own)[1]
        }
        assert sorted(seasons) == [2008, 2009, 2010]
        assert [seasons[2009]] == stored_season
        contracts = read_raw_rows(database)[0]
        assert [row["external_id"] for row in contracts] == [
            "other",
            "rich-elc",
            MINIMAL_ID,
        ]


@pytest.fixture
def season_table(database) -> Generator[None]:
    """Remove any season a run adds, so later tests see the migrated seasons."""
    with database.connect() as connection:
        last = connection.execute(
            text("SELECT max(start_year) FROM seasons")
        ).scalar_one()
    try:
        yield
    finally:
        with database.begin() as connection:
            connection.execute(text("TRUNCATE contracts CASCADE"))
            connection.execute(text("TRUNCATE player_team_stints"))
            connection.execute(
                text("DELETE FROM seasons WHERE start_year>:last"), {"last": last}
            )


@pytest.mark.integration
class TestContractSeasonWindow:
    """Seasons written reach ten years back and no further than the last season."""

    @pytest.fixture
    def player(self, season_table, database):
        seed_player(database, 8501, season=2016)

    @pytest.mark.parametrize(
        ("years", "last_season", "start", "end"),
        [
            pytest.param((2005, 2006, 2016, 2017), 2016, 2006, 2016, id="range"),
            pytest.param((2016, 2040), 2041, 2016, 2016, id="no-such-season"),
        ],
    )
    def test_contract_spans_only_known_seasons_in_the_window(
        self, player, database, years, last_season, start, end
    ):
        capspace_client.run_contract_sync(
            FixtureSession(body=season_page("window", *years)),
            dry_run=False,
            first_season=2016,
            last_season=last_season,
            workers=1,
        )

        contracts, seasons, _ = read_raw_rows(database)
        assert [(row["start_season"], row["end_season"]) for row in contracts] == [
            (start, end)
        ]
        assert [row["season_start_year"] for row in seasons] == [2016]


@pytest.mark.integration
class TestRosterRunCreatesUpcomingSeasons:
    @pytest.fixture
    def newest_season(self, season_table, database):
        seed_player(database, 8502)
        with database.begin() as connection:
            newest = connection.execute(
                text("SELECT max(start_year) FROM seasons")
            ).scalar_one()
            connection.execute(
                text(
                    """INSERT INTO player_team_stints
                           (player_id,season_start_year,team_id)
                       VALUES (8502,:y,900)"""
                ),
                {"y": newest},
            )
        return newest

    def test_rows_reach_a_season_the_table_did_not_have(self, newest_season, database):
        page = season_page(
            "upcoming", newest_season, newest_season + 1, newest_season + 2
        )

        capspace_client.ingest_current_contracts(
            FixtureSession(body=page),
            season=newest_season,
            horizon_years=1,
            workers=1,
        )

        seasons = read_raw_rows(database)[1]
        assert sorted(row["season_start_year"] for row in seasons) == [
            newest_season,
            newest_season + 1,
        ]


@pytest.fixture
def candidate_players(database):
    """8201 has two external ids and two stints; 8300 has no external id.

    8301 has an NHL id but no played season and no stint in 2008.
    """
    seed_player(database, 8201)
    with database.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO teams (id,abbreviation,name) VALUES (901,'ANA','Anaheim Ducks')"
            )
        )
        add_external_id(connection, 8201, "capwages", "pavel-datsyuk")
        add_player(connection, 8300)
        add_skater_season(connection, 8300, 2008)
        add_player(connection, 8301, nhl_id="8500001")
        connection.execute(
            text(
                """INSERT INTO player_team_stints (player_id,season_start_year,team_id)
                   VALUES (8201,2008,900),(8201,2008,901),(8300,2008,900),
                          (8301,2009,900)"""
            )
        )


@pytest.mark.integration
class TestCandidatesAreSelectedOncePerPlayer:
    @pytest.mark.parametrize(
        ("filters", "keys"),
        [
            pytest.param({}, ["8300", "8467514"], id="everyone"),
            pytest.param({"player_id": 8201}, ["8467514"], id="player-id"),
            pytest.param({"nhl_id": "8467514"}, ["8467514"], id="nhl-id"),
            pytest.param({"limit": 1}, ["8467514"], id="limit"),
        ],
    )
    @pytest.mark.parametrize(
        "selection",
        [
            pytest.param(CandidateSelection.STAT_GAPS, id="historical"),
            pytest.param(CandidateSelection.CURRENT_ROSTER, id="roster"),
        ],
    )
    def test_one_row_set_per_selected_player(
        self, candidate_players, database, selection, filters, keys
    ):
        session = FixtureSession(body=FIXTURE.read_text(encoding="utf-8"))

        capspace_client.run_historical_contracts(
            session,
            options=HistoricalContractOptions(
                first_season=2008,
                last_season=2009,
                workers=1,
                selection=selection,
                **filters,
            ),
            dry_run=False,
        )

        contracts, _, records = read_raw_rows(database)
        assert session.requests == ["https://cap-space.com/person/nhl:8467514"]
        assert sorted(row["external_key"] for row in records) == keys
        assert [row["player_id"] for row in contracts] == [8201]


@pytest.mark.integration
class TestBatchInputsAreReadTogether:
    def test_one_read_covers_the_players_of_the_batch(
        self, candidate_players, database
    ):
        with database.begin() as connection:
            connection.execute(
                text(
                    """INSERT INTO player_team_stints
                           (player_id,season_start_year,team_id,joined_on)
                       VALUES (8300,2008,900,'2008-10-01')"""
                )
            )
        batch = tuple(
            Candidate(
                player_id=player_id,
                first_name="Fixture",
                last_name="Player",
                nhl_id=None,
                missing_seasons=(2008,),
            )
            for player_id in (8201, 8300, 8302)
        )
        statements = []

        def record_statement(connection, cursor, statement, *rest):
            statements.append(statement)

        with database.connect() as connection:
            event.listen(connection, "before_cursor_execute", record_statement)
            inputs = persistence.PostgresContractRepository(
                connection=connection
            ).load_batch_inputs(
                batch, HistoricalContractOptions(first_season=2016, last_season=2017)
            )

        assert len(statements) == 3
        assert sorted(inputs.season_caps) == list(range(2006, 2018))
        assert inputs.team_lookup == {
            "det": 900,
            "detroit red wings": 900,
            "ana": 901,
            "anaheim ducks": 901,
        }
        assert {
            player_id: {season: sorted(teams) for season, teams in stints.items()}
            for player_id, stints in inputs.stint_teams.items()
        } == {8201: {2008: [900, 901]}, 8300: {2008: [900]}}


@pytest.mark.integration
class TestCapHitConflictLeavesTheContractAlone:
    @pytest.fixture
    def conflicting_contract(self, rich_player, database):
        with database.begin() as connection:
            contract_id = add_contract(
                connection, 8201, "rich-elc", seasons=((2008, 90000000), (2009, 1))
            )
        return contract_id, rows_of_contract(database, contract_id)

    def test_conflict_is_counted_and_nothing_is_written(
        self, conflicting_contract, database
    ):
        contract_id, before = conflicting_contract

        result = apply_page(RICH_PAGE, force=True)

        assert result["reconciliation_conflicts"] == 1
        assert rows_of_contract(database, contract_id) == before
        contracts, seasons, _ = read_raw_rows(database)
        assert [row["external_id"] for row in contracts] == ["rich-elc", MINIMAL_ID]
        assert sorted(row["season_start_year"] for row in seasons) == [2008, 2009, 2012]


# Report evidence: every figure the coverage report and current summary return.


def add_status_record(connection, source, entity_type, external_key, payload):
    connection.execute(
        text(
            """INSERT INTO source_records
                   (source_id,entity_type,external_key,payload_hash,payload)
               SELECT id,:t,:k,:k,CAST(:p AS jsonb)
                 FROM data_sources WHERE code=:code"""
        ),
        {
            "t": entity_type,
            "k": external_key,
            "p": json.dumps(payload),
            "code": source,
        },
    )


@pytest.mark.integration
class TestContractReportFigures:
    @pytest.fixture
    def seeded_reports(self, database):
        """8503 misses three seasons; 8501 and 8502 tie on two; 8504 is covered."""
        with database.begin() as connection:
            for player_id in (8502, 8501, 8503, 8504):
                add_player(connection, player_id)
            for player_id, year in (
                (8501, 2008),
                (8501, 2009),
                (8501, 2010),
                (8502, 2009),
                (8503, 2008),
                (8503, 2009),
                (8503, 2010),
                (8504, 2007),
                (8504, 2009),
                (8504, 2011),
            ):
                add_skater_season(connection, player_id, year)
            add_goalie_season(connection, 8502, 2008)
            add_goalie_season(connection, 8502, 2009)
            add_skater_season(connection, 8504, 2008, game_type=3)
            add_goalie_season(connection, 8504, 2010, games=0)
            for player_id, external_id, years in (
                (8501, "covers-2008", (2008,)),
                (8502, "later", (2011,)),
                (8503, "earlier", (2007,)),
                (8504, "current", (2009, 2010)),
                (8504, "extension", (2011,)),
            ):
                add_contract(
                    connection,
                    player_id,
                    external_id,
                    seasons=tuple((year, 90_000_000) for year in years),
                )
            for source, entity, key, payload in (
                ("capspace", "capspace", "a", {"status": "succeeded"}),
                ("capspace", "capspace", "b", {"status": "succeeded"}),
                ("capspace", "capspace", "c", {"status": "failed"}),
                ("capwages", "capwages", "d", {"status": "succeeded"}),
                ("capwages", "capwages", "e", {}),
                ("capspace", "capwages", "f", {"status": "failed"}),
                ("capwages", "capspace", "g", {"status": "failed"}),
                ("nhl", "capspace", "h", {"status": "failed"}),
            ):
                add_status_record(
                    connection, source, f"{entity}_player_profile", key, payload
                )

    def test_coverage_report(self, seeded_reports):
        report = persistence.load_coverage_report(first_season=2008, last_season=2010)

        assert report == {
            "total_player_seasons": 9,
            "covered_player_seasons": 2,
            "missing_player_seasons": 7,
            "coverage_pct": 22.22,
            "missing_by_season": {2008: 2, 2009: 3, 2010: 2},
            "missing_by_player": [
                {"player_id": 8503, "player": "Other 8503", "count": 3},
                {"player_id": 8501, "player": "Other 8501", "count": 2},
                {"player_id": 8502, "player": "Other 8502", "count": 2},
            ],
            "source_outcomes": {
                "capspace": {"succeeded": 2, "failed": 1},
                "capwages": {"succeeded": 1, None: 1},
            },
        }
        assert str(report["missing_by_season"]) == "{2008: 2, 2009: 3, 2010: 2}"

    def test_current_contract_summary(self, seeded_reports):
        assert persistence.load_current_contract_summary(season=2009) == {
            "players": 2,
            "contracts": 3,
            "contract_seasons": 4,
            "cached": 1,
        }
