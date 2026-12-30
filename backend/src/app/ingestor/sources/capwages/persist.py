"""Typed PostgreSQL adapter for the active CapWages snapshot."""

from collections import defaultdict
from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import Date, bindparam, func, literal, or_, select, true
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Connection

from app.db.database import open_database_connection_transaction
from app.db.models.contracts import Contract as ContractRecord
from app.db.models.contracts import ContractSeason as ContractSeasonRecord
from app.db.models.ingestion import DataSource, Season
from app.db.models.players import Player as PlayerRecord, PlayerExternalId
from app.db.models.teams import Team as TeamRecord
from app.util.observability.domain import DiagnosticContext
from app.ingestor.pipeline.errors import (
    MissingSourceSnapshotError,
)
from app.ingestor.pipeline.contracts.domain import (
    ActiveContractSnapshot,
    ActivePlayer,
    ActiveSeasonWrite,
    ActiveContractWrite,
)
from app.ingestor.pipeline.contracts.policy import ActiveSeasonCapPolicy
from app.ingestor.pipeline.contracts.repository import SeasonWrite, stamp_update_time
from app.ingestor.pipeline.domain import Player
from app.ingestor.pipeline.repository import (
    ensure_seasons as _ensure_seasons,
)
from app.ingestor.pipeline.repository import (
    ensure_teams as _ensure_teams,
)
from app.ingestor.pipeline.repository import (
    link_external_id as _link_external_id,
)
from app.ingestor.pipeline.repository import (
    load_source_ids as _source_ids,
)
from app.ingestor.pipeline.repository import (
    upsert_player,
)
from app.ingestor.pipeline.util import (
    normalize_nationality as _nationality,
)
from app.ingestor.pipeline.util import (
    normalize_position as _position,
)
from app.ingestor.pipeline.util import (
    split_name as _split_name,
)
from app.ingestor.sources.capwages.client import (
    ActiveContractRepository,
    StoredContractInputs,
)


type ActiveContractCounts = tuple[int, int]


def upsert_active_season(connection: Connection, write: ActiveSeasonWrite) -> int:
    year = write.detail.season_start_year
    cap_hit = write.detail.cap_hit_cents
    cap_row = connection.execute(
        select(Season.salary_cap_cents).where(Season.start_year == year)
    ).first()
    cap_pct = (
        Decimal(cap_hit) / cap_row[0]
        if cap_row is not None and cap_row[0] not in (None, 0)
        else None
    )
    if violation := ActiveSeasonCapPolicy(
        external_id=write.external_id, season=year
    ).find_violation(cap_pct):
        raise violation
    season_existed = (
        connection.execute(
            select(literal(1)).where(
                ContractSeasonRecord.contract_id == write.contract_id,
                ContractSeasonRecord.season_start_year == year,
            )
        ).first()
        is not None
    )
    # The shared pipeline's row, so both paths store these columns in one form.
    row = SeasonWrite(
        contract_id=write.contract_id,
        season=write.detail,
        owning_team_id=write.owning_team_id,
        cap_percentage=cap_pct,
        source_code="capwages",
    )
    statement = insert(ContractSeasonRecord).values(row.insert_values)
    incoming = statement.excluded
    stored = ContractSeasonRecord
    # A value the page no longer gives keeps the stored one.
    base_salary = func.coalesce(incoming.base_salary_cents, stored.base_salary_cents)
    signing_bonus = func.coalesce(
        incoming.signing_bonus_cents, stored.signing_bonus_cents
    )
    total_cash = stored.total_cash_cents
    if (
        write.detail.base_salary_cents is not None
        or write.detail.signing_bonus_cents is not None
    ):
        total_cash = func.coalesce(
            base_salary + func.coalesce(signing_bonus, 0), stored.total_cash_cents
        )
    # Missing keys are added as null; only non-null page values replace stored ones.
    clauses = incoming.clauses.concat(stored.clauses)
    if write.detail.clause is not None or write.detail.minors_salary_cents is not None:
        clauses = clauses.concat(func.jsonb_strip_nulls(incoming.clauses))
    connection.execute(
        statement.on_conflict_do_update(
            index_elements=[
                ContractSeasonRecord.contract_id,
                ContractSeasonRecord.season_start_year,
            ],
            set_=stamp_update_time(
                ContractSeasonRecord,
                {
                    "owning_team_id": func.coalesce(
                        incoming.owning_team_id, stored.owning_team_id
                    ),
                    "cap_hit_cents": incoming.cap_hit_cents,
                    "cap_percentage": func.coalesce(
                        incoming.cap_percentage, stored.cap_percentage
                    ),
                    "is_slide": incoming.is_slide,
                    "base_salary_cents": base_salary,
                    "signing_bonus_cents": signing_bonus,
                    "performance_bonus_cents": func.coalesce(
                        incoming.performance_bonus_cents,
                        stored.performance_bonus_cents,
                    ),
                    "total_cash_cents": total_cash,
                    "clauses": clauses,
                },
            ),
        ).inline()
    )
    return int(not season_existed)


def upsert_active_contract(
    connection: Connection, write: ActiveContractWrite
) -> ActiveContractCounts:
    details = write.contract.seasons
    years = [season.season_start_year for season in details]
    start, end = min(years), max(years)
    external_id = f"{write.item.slug}:{start}:{end}:{write.index}"
    contract_existed = (
        connection.execute(
            select(literal(1)).where(
                ContractRecord.source_id == write.source_id,
                ContractRecord.external_id == external_id,
            )
        ).first()
        is not None
    )
    total_cents = write.contract.total_value_cents
    average_cents = details[0].cap_hit_cents
    expiry = write.contract.expiry_status
    contract_type = write.contract.contract_type
    statement = insert(ContractRecord).values(
        player_id=write.player_id,
        signing_team_id=write.signing_team_id,
        source_id=write.source_id,
        external_id=external_id,
        start_season=start,
        end_season=end,
        term_years=len(years),
        contract_type=contract_type,
        expiry_status=expiry,
        total_value_cents=total_cents,
        signed_on=write.contract.signed_on,
        average_value_cents=average_cents,
        is_entry_level="ENTRY"
        in (contract_type if contract_type is not None else "").upper()
        or "ELC" in (contract_type if contract_type is not None else "").upper(),
        source_payload=write.contract.source_payload,
    )
    incoming = statement.excluded
    stored = ContractRecord
    # A value the page no longer gives keeps the stored one. Without a signing
    # team on the page, the player's current team only fills an empty column.
    signing_team_id = (
        func.coalesce(stored.signing_team_id, incoming.signing_team_id)
        if write.contract.signing_team is None
        else func.coalesce(incoming.signing_team_id, stored.signing_team_id)
    )
    entry_level = (
        stored.is_entry_level if contract_type is None else incoming.is_entry_level
    )
    contract_id = connection.execute(
        statement.on_conflict_do_update(
            index_elements=[ContractRecord.source_id, ContractRecord.external_id],
            index_where=ContractRecord.source_id.is_not(None)
            & ContractRecord.external_id.is_not(None),
            set_=stamp_update_time(
                ContractRecord,
                {
                    "player_id": incoming.player_id,
                    "signed_on": func.coalesce(incoming.signed_on, stored.signed_on),
                    "signing_team_id": signing_team_id,
                    "start_season": incoming.start_season,
                    "end_season": incoming.end_season,
                    "term_years": incoming.term_years,
                    "contract_type": func.coalesce(
                        incoming.contract_type, stored.contract_type
                    ),
                    "expiry_status": func.coalesce(
                        incoming.expiry_status, stored.expiry_status
                    ),
                    "total_value_cents": func.coalesce(
                        incoming.total_value_cents, stored.total_value_cents
                    ),
                    "average_value_cents": incoming.average_value_cents,
                    "is_entry_level": entry_level,
                    "source_payload": incoming.source_payload,
                },
            ),
        ).returning(ContractRecord.id)
    ).scalar_one()
    seasons_created = sum(
        upsert_active_season(
            connection,
            ActiveSeasonWrite(
                contract_id=contract_id,
                external_id=external_id,
                owning_team_id=write.owning_team_id,
                detail=detail,
            ),
        )
        for detail in details
    )
    return int(not contract_existed), seasons_created


def name_match_is_player(
    connection: Connection, player_id: int, capwages_id: int, item: ActivePlayer
) -> bool:
    # The slug mapping decides; birth dates are compared only when unmapped.
    mapped_player_id = (
        select(PlayerExternalId.player_id)
        .where(
            PlayerExternalId.source_id == capwages_id,
            PlayerExternalId.external_id == item.slug,
        )
        .scalar_subquery()
    )
    # A bound parameter keeps "= NULL" for a missing date; "== None" is "IS NULL".
    birth_date = bindparam("birth_date", item.birth_date, type_=Date)
    return connection.execute(
        select(
            func.coalesce(
                mapped_player_id == PlayerRecord.id,
                PlayerRecord.birth_date == birth_date,
                true(),
            )
        ).where(PlayerRecord.id == player_id)
    ).scalar_one()


def resolve_active_player(
    connection: Connection,
    item: ActivePlayer,
    capwages_id: int,
    by_name: dict[tuple[str, str], list[int]],
) -> int:
    first, last = _split_name(item.name)
    matches = [
        candidate_id
        for candidate_id in by_name.get((first.lower(), last.lower()), [])
        if name_match_is_player(connection, candidate_id, capwages_id, item)
    ]
    if len(matches) == 1:
        player_id = matches[0]
        _link_external_id(
            connection,
            player_id,
            capwages_id,
            item.slug,
            item.name,
            item.slug,
        )
        return player_id
    player_id = upsert_player(
        connection,
        capwages_id,
        Player(
            external_id=item.slug,
            name=item.name,
            source_slug=item.slug,
            birth_date=item.birth_date,
            position=_position(item.position),
            nationality=_nationality(item.nationality),
        ),
        keep_last_name_for_one_word=True,
    )
    by_name[(first.lower(), last.lower())].append(player_id)
    return player_id


def save_active_snapshot(
    connection: Connection, snapshot: ActiveContractSnapshot
) -> dict[str, int | str]:
    players = tuple(profile.player for profile in snapshot.profiles)
    contracts_by_slug = {
        profile.player.slug: profile.contracts for profile in snapshot.profiles
    }
    sources = _source_ids(connection)
    capwages_id = sources["capwages"]
    contract_teams = [
        contract.signing_team
        for contracts in contracts_by_slug.values()
        for contract in contracts
    ]
    team_ids = _ensure_teams(
        connection, [item.team for item in players] + contract_teams
    )
    contract_years = [
        season.season_start_year
        for contracts in contracts_by_slug.values()
        for contract in contracts
        for season in contract.seasons
    ]
    _ensure_seasons(connection, contract_years)
    names = connection.execute(
        select(
            PlayerRecord.id,
            func.lower(PlayerRecord.first_name),
            func.lower(PlayerRecord.last_name),
        )
    )
    by_name = defaultdict(list)
    for player_id, first, last in names:
        by_name[(first, last)].append(player_id)
    contract_count = season_count = contract_created_count = season_created_count = 0
    for item in players:
        player_id = resolve_active_player(connection, item, capwages_id, by_name)
        for index, contract in enumerate(contracts_by_slug[item.slug]):
            created, seasons_created = upsert_active_contract(
                connection,
                ActiveContractWrite(
                    player_id=player_id,
                    source_id=capwages_id,
                    item=item,
                    contract=contract,
                    index=index,
                    signing_team_id=team_ids.get(
                        str(
                            contract.signing_team
                            if contract.signing_team is not None
                            else item.team
                        ).upper()
                    ),
                    owning_team_id=team_ids.get(item.team),
                ),
            )
            contract_count += 1
            season_count += len(contract.seasons)
            contract_created_count += created
            season_created_count += seasons_created
    records_created = contract_created_count + season_created_count
    return {
        "players": len(players),
        "contracts": contract_count,
        "contract_seasons": season_count,
        "profile_failures": len(snapshot.failed_slugs),
        "records_read": len(players) + contract_count + season_count,
        "records_created": records_created,
        "records_updated": contract_count + season_count - records_created,
        "records_skipped": len(snapshot.failed_slugs),
        "reconciliation_policy": "retain_missing",
    }


def load_contract_inputs(connection: Connection) -> StoredContractInputs:
    """Read the caps and teams a save uses, without the rows a save can insert.

    A save inserts missing seasons without a cap and missing teams with nothing
    but their abbreviation. Counting those would make the next identical run look
    changed, although it resolves every contract to the same values.
    """
    caps = connection.execute(
        select(Season.start_year, Season.salary_cap_cents).where(
            Season.salary_cap_cents.is_not(None)
        )
    )
    teams = connection.execute(
        select(TeamRecord.abbreviation, TeamRecord.id).where(
            or_(
                TeamRecord.name != TeamRecord.abbreviation,
                TeamRecord.city.is_not(None),
                TeamRecord.nhl_team_id.is_not(None),
                TeamRecord.nhl_franchise_id.is_not(None),
            )
        )
    )
    return StoredContractInputs(
        salary_caps={year: cap for year, cap in caps},
        team_ids={abbreviation: team_id for abbreviation, team_id in teams},
    )


@dataclass(slots=True, kw_only=True, frozen=True)
class PostgresActiveContractRepository:
    connection: Connection

    def load_stored_inputs(self) -> StoredContractInputs:
        return load_contract_inputs(self.connection)

    def save_snapshot(self, snapshot: ActiveContractSnapshot) -> dict[str, int | str]:
        return save_active_snapshot(self.connection, snapshot)


@contextmanager
def open_active_repository(
    *, context: DiagnosticContext | None = None
) -> Generator[ActiveContractRepository]:
    with open_database_connection_transaction(context=context) as connection:
        yield PostgresActiveContractRepository(connection=connection)


@dataclass(slots=True, kw_only=True, frozen=True)
class ContextualActiveRepositoryFactory:
    context: DiagnosticContext | None

    def __call__(self) -> AbstractContextManager[ActiveContractRepository]:
        return open_active_repository(context=self.context)


def load_capwages_summary() -> dict[str, int]:
    linked_players = (
        select(func.count(PlayerExternalId.player_id.distinct()))
        .where(PlayerExternalId.source_id == DataSource.id)
        .scalar_subquery()
    )
    stored_contracts = (
        select(func.count())
        .select_from(ContractRecord)
        .where(ContractRecord.source_id == DataSource.id)
        .scalar_subquery()
    )
    stored_seasons = (
        select(func.count())
        .select_from(ContractSeasonRecord)
        .join(ContractRecord, ContractRecord.id == ContractSeasonRecord.contract_id)
        .where(ContractRecord.source_id == DataSource.id)
        .scalar_subquery()
    )
    with open_database_connection_transaction() as connection:
        players, contracts, contract_seasons = connection.execute(
            select(linked_players, stored_contracts, stored_seasons)
            .select_from(DataSource)
            .where(DataSource.code == "capwages")
        ).one()
    if contracts == 0:
        raise MissingSourceSnapshotError(source="CapWages")
    return {
        "players": players,
        "contracts": contracts,
        "contract_seasons": contract_seasons,
        "cached": 1,
    }
