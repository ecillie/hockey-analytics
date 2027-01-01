"""PostgreSQL candidate selection, reconciliation, snapshots, and coverage."""

import hashlib
import json
from collections import Counter
from collections.abc import Callable, Collection, Generator, Iterable, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from decimal import Decimal
from types import MappingProxyType
from typing import Protocol, runtime_checkable

from app.db.database import open_database_connection_transaction
from app.db.models.contracts import Contract as ContractRecord
from app.db.models.contracts import ContractSeason as ContractSeasonRecord
from app.db.models.ingestion import DataSource, Season, SourceRecord
from app.db.models.players import Player, PlayerExternalId, PlayerTeamStint
from app.db.models.stats import GoalieSeasonStat, SkaterSeasonStat
from app.db.models.teams import Team
from app.util.observability.domain import DiagnosticContext
from app.ingestor.pipeline.contracts.domain import (
    Candidate,
    CandidateSelection,
    ContractBatchInputs,
    ContractSeason,
    ParsedContract,
    ProfileResult,
    ProfileSource,
    ProfileStatus,
    ProfileStatuses,
    StoredContract,
)
from app.ingestor.pipeline.contracts.errors import (
    MissingContractError,
    MissingContractSourceError,
)
from app.ingestor.pipeline.contracts.domain import HistoricalContractOptions
from app.ingestor.pipeline.contracts.policy import find_option_violation
from app.ingestor.pipeline.contracts.policy import (
    ContractReconciliationPolicy,
    are_contracts_compatible,
)
from app.ingestor.pipeline.contracts.util import group_source_records
from app.ingestor.pipeline.tracking.ingestion_tracking import current_run_id
from app.ingestor.pipeline.repository import (
    ensure_seasons,
)
from app.ingestor.pipeline.contracts.schemas.contracts import (
    normalize_contracts,
)
from app.ingestor.pipeline.contracts.util import clean_text as _clean_text
from sqlalchemy import (
    CTE,
    Boolean,
    ColumnElement,
    Select,
    Text,
    case,
    cast,
    exists,
    func,
    insert,
    literal,
    or_,
    select,
    true,
    union,
    update,
)
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.engine import Connection
from sqlalchemy.orm import aliased

DEFAULT_FIRST_SEASON = HistoricalContractOptions().first_season
DEFAULT_LAST_SEASON = HistoricalContractOptions().last_season
CAPSPACE_SOURCE = ProfileSource.CAPSPACE
# Rows per statement for contract season and source record writes.
INSERT_PAGE_SIZE = 500

type ExistingContractSeason = tuple[int, int]


def build_played_seasons(
    record: type[SkaterSeasonStat] | type[GoalieSeasonStat],
    first_season: int,
    last_season: int,
) -> Select:
    return (
        select(record.player_id, record.season_start_year)
        .distinct()
        .where(
            record.game_type == 2,
            func.coalesce(record.games_played, 0) > 0,
            record.season_start_year.between(first_season, last_season),
        )
    )


def build_stat_seasons(first_season: int, last_season: int) -> CTE:
    """Player seasons with a played regular-season game in either stats table."""
    return union(
        build_played_seasons(SkaterSeasonStat, first_season, last_season),
        build_played_seasons(GoalieSeasonStat, first_season, last_season),
    ).cte("stat_seasons")


def build_missing_contract_predicate(stat_seasons: CTE) -> ColumnElement[bool]:
    """True for a stat season that no stored contract season covers."""
    return ~exists(
        select(literal(1))
        .select_from(ContractRecord)
        .join(
            ContractSeasonRecord,
            ContractSeasonRecord.contract_id == ContractRecord.id,
        )
        .where(
            ContractRecord.player_id == stat_seasons.c.player_id,
            ContractSeasonRecord.season_start_year == stat_seasons.c.season_start_year,
        )
    )


def join_nhl_external_id(statement: Select) -> Select:
    return statement.outerjoin(DataSource, DataSource.code == "nhl").outerjoin(
        PlayerExternalId,
        (PlayerExternalId.player_id == Player.id)
        & (PlayerExternalId.source_id == DataSource.id),
    )


def select_candidates(
    connection: Connection,
    *,
    first_season: int = DEFAULT_FIRST_SEASON,
    last_season: int = DEFAULT_LAST_SEASON,
    player_id: int | None = None,
    nhl_id: str | None = None,
    limit: int | None = None,
    force: bool = False,
) -> list[Candidate]:
    stat_seasons = build_stat_seasons(first_season, last_season)
    season = stat_seasons.c.season_start_year
    statement = join_nhl_external_id(
        select(
            stat_seasons.c.player_id,
            Player.first_name,
            Player.last_name,
            PlayerExternalId.external_id,
            func.array_agg(aggregate_order_by(season, season.asc())),
        )
        .select_from(stat_seasons)
        .join(Player, Player.id == stat_seasons.c.player_id)
    )
    if player_id is not None:
        statement = statement.where(Player.id == player_id)
    if nhl_id is not None:
        statement = statement.where(PlayerExternalId.external_id == str(nhl_id))
    if not force:
        statement = statement.where(build_missing_contract_predicate(stat_seasons))
    statement = (
        statement.group_by(
            stat_seasons.c.player_id,
            Player.first_name,
            Player.last_name,
            PlayerExternalId.external_id,
        )
        .order_by(stat_seasons.c.player_id)
        .limit(limit)
    )
    return [
        Candidate(
            player_id=int(row[0]),
            first_name=row[1],
            last_name=row[2],
            nhl_id=str(row[3]) if row[3] not in (None, "") else None,
            missing_seasons=tuple(row[4]),
        )
        for row in connection.execute(statement)
    ]


def select_current_roster_candidates(
    connection: Connection,
    *,
    first_season: int,
    last_season: int,
    player_id: int | None = None,
    nhl_id: str | None = None,
    limit: int | None = None,
) -> list[Candidate]:
    """Players on a roster in ``first_season``, targeting every season to ``last_season``.

    Current and future contract seasons change with signings and trades, so
    these are refreshed every run instead of only when a gap exists.
    """
    statement = join_nhl_external_id(
        select(
            Player.id,
            Player.first_name,
            Player.last_name,
            PlayerExternalId.external_id,
        )
        .distinct()
        .select_from(PlayerTeamStint)
        .join(Player, Player.id == PlayerTeamStint.player_id)
    ).where(PlayerTeamStint.season_start_year == first_season)
    if player_id is not None:
        statement = statement.where(Player.id == player_id)
    if nhl_id is not None:
        statement = statement.where(PlayerExternalId.external_id == str(nhl_id))
    statement = statement.order_by(Player.id).limit(limit)
    seasons = tuple(range(first_season, last_season + 1))
    return [
        Candidate(
            player_id=int(row[0]),
            first_name=row[1],
            last_name=row[2],
            nhl_id=str(row[3]) if row[3] not in (None, "") else None,
            missing_seasons=seasons,
        )
        for row in connection.execute(statement)
    ]


def load_team_lookup(connection: Connection) -> dict[str, int]:
    # Names are not unique. Without an order, a rewritten row could change which
    # team a shared name means, although no team changed.
    rows = connection.execute(
        select(Team.id, Team.abbreviation, Team.name).order_by(Team.id)
    )
    lookup: dict[str, int] = {}
    for team_id, abbreviation, name in rows:
        for value in (abbreviation, name):
            key = _clean_text(value).casefold()
            if key != "":
                lookup[key] = int(team_id)
    return lookup


@dataclass(slots=True, kw_only=True, frozen=True)
class PersistenceContext:
    season_caps: Mapping[int, int | None]
    team_lookup: Mapping[str, int]


def load_persistence_context(
    connection: Connection,
    first_season: int,
    last_season: int,
) -> PersistenceContext:
    rows = connection.execute(
        select(Season.start_year, Season.salary_cap_cents).where(
            Season.start_year.between(first_season - 10, last_season)
        )
    )
    return PersistenceContext(
        season_caps=MappingProxyType({int(year): cap for year, cap in rows}),
        team_lookup=MappingProxyType(load_team_lookup(connection)),
    )


def load_stint_teams(
    connection: Connection, player_ids: Iterable[int]
) -> dict[int, dict[int, tuple[int, ...]]]:
    """Team ids by player, then by season, in no particular order."""
    rows = connection.execute(
        select(
            PlayerTeamStint.player_id,
            PlayerTeamStint.season_start_year,
            PlayerTeamStint.team_id,
        )
        .distinct()
        .where(PlayerTeamStint.player_id.in_(list(player_ids)))
    )
    stints: dict[int, dict[int, tuple[int, ...]]] = {}
    for player_id, season, team_id in rows:
        teams = stints.setdefault(int(player_id), {})
        teams[int(season)] = (*teams.get(int(season), ()), int(team_id))
    return stints


def resolve_team_id(
    team_lookup: Mapping[str, int],
    stint_teams: dict[int, tuple[int, ...]],
    season: int,
    explicit: str | None,
) -> int | None:
    explicit_id = team_lookup.get(_clean_text(explicit).casefold())
    if explicit_id is not None:
        return explicit_id
    teams = stint_teams.get(season, ())
    return teams[0] if len(teams) == 1 else None


def build_contract_row(connection: Connection, contract_id: int) -> StoredContract:
    row = connection.execute(
        select(
            ContractRecord.id,
            ContractRecord.player_id,
            ContractRecord.signing_team_id,
            ContractRecord.total_value_cents,
        ).where(ContractRecord.id == contract_id)
    ).one_or_none()
    if row is None:
        raise MissingContractError(contract_id=contract_id)
    return StoredContract(
        contract_id=row.id,
        player_id=row.player_id,
        signing_team_id=row.signing_team_id,
        total_value_cents=row.total_value_cents,
    )


@dataclass(slots=True, kw_only=True, frozen=True)
class ResolvedContract:
    contract_id: int | None
    existing_seasons: Mapping[int, ExistingContractSeason]


def calculate_average_value(contract: ParsedContract) -> int | None:
    if contract.total_value_cents is None:
        return None
    return contract.total_value_cents // contract.term_years


def record_conflict(summary: Counter[str]) -> None:
    summary["reconciliation_conflicts"] += 1
    summary["records_skipped"] += 1


@dataclass(slots=True, kw_only=True, frozen=True)
class ContractWriteContext:
    player_id: int
    source_id: int
    contract: ParsedContract
    signing_team_id: int | None
    seasons: tuple[ContractSeason, ...]
    seasons_to_write: tuple[ContractSeason, ...]

    @property
    def start(self) -> int:
        return min(row.season_start_year for row in self.seasons)

    @property
    def end(self) -> int:
        return max(row.season_start_year for row in self.seasons)


def find_matching_contract_id(
    connection: Connection,
    context: ContractWriteContext,
) -> tuple[int | None, bool]:
    # literal() keeps a missing external id as "= NULL", which matches nothing;
    # comparing with None would render "IS NULL".
    source_match = connection.execute(
        select(ContractRecord.id).where(
            ContractRecord.source_id == context.source_id,
            ContractRecord.external_id == literal(context.contract.external_id),
        )
    ).one_or_none()
    policy = ContractReconciliationPolicy(
        player_id=context.player_id,
        incoming=context.contract,
        signing_team_id=context.signing_team_id,
    )
    if source_match is not None:
        existing = build_contract_row(connection, int(source_match.id))
        return existing.contract_id, policy.find_violation((existing,)) is not None

    contract_ids = connection.execute(
        select(ContractRecord.id).where(
            ContractRecord.player_id == context.player_id,
            ContractRecord.start_season == context.start,
            ContractRecord.end_season == context.end,
            ContractRecord.term_years == context.contract.term_years,
        )
    ).scalars()
    matches = tuple(
        build_contract_row(connection, int(contract_id))
        for contract_id in contract_ids.all()
    )
    conflict = policy.find_violation(matches) is not None
    return (matches[0].contract_id if len(matches) == 1 else None), conflict


def load_contract_seasons(
    connection: Connection,
    contract_id: int,
    seasons: Iterable[ContractSeason],
) -> dict[int, ExistingContractSeason]:
    rows = connection.execute(
        select(
            ContractSeasonRecord.id,
            ContractSeasonRecord.season_start_year,
            ContractSeasonRecord.cap_hit_cents,
        ).where(
            ContractSeasonRecord.contract_id == contract_id,
            ContractSeasonRecord.season_start_year.in_(
                [row.season_start_year for row in seasons]
            ),
        )
    )
    return {
        int(season): (int(season_id), cap_hit) for season_id, season, cap_hit in rows
    }


def resolve_contract(
    connection: Connection,
    context: ContractWriteContext,
    *,
    summary: Counter[str],
    preview: bool,
) -> ResolvedContract | None:
    contract = context.contract
    contract_id, conflict = find_matching_contract_id(connection, context)
    if conflict:
        record_conflict(summary)
        return None

    existing_seasons: dict[int, ExistingContractSeason] = {}
    if contract_id is not None:
        existing = build_contract_row(connection, contract_id)
        if not are_contracts_compatible(existing, contract, context.signing_team_id):
            record_conflict(summary)
            return None
        existing_seasons = load_contract_seasons(
            connection, contract_id, context.seasons_to_write
        )
        if any(
            existing_seasons.get(row.season_start_year, (0, None))[1]
            not in (None, row.cap_hit_cents)
            for row in context.seasons_to_write
        ):
            record_conflict(summary)
            return None
        summary["contracts_matched"] += 1
        if not preview:
            fill_missing_contract_values(connection, contract_id, context)
        return ResolvedContract(
            contract_id=contract_id, existing_seasons=MappingProxyType(existing_seasons)
        )

    summary["contracts_created"] += 1
    if not preview:
        contract_id = insert_contract(connection, context)
    return ResolvedContract(
        contract_id=contract_id, existing_seasons=MappingProxyType(existing_seasons)
    )


def fill_missing_contract_values(
    connection: Connection, contract_id: int, context: ContractWriteContext
) -> None:
    contract = context.contract
    payload = contract.source_payload
    values = {
        "signed_on": func.coalesce(ContractRecord.signed_on, contract.signed_on),
        "signing_team_id": func.coalesce(
            ContractRecord.signing_team_id, context.signing_team_id
        ),
        "contract_type": func.coalesce(
            ContractRecord.contract_type, contract.contract_type
        ),
        "expiry_status": func.coalesce(
            ContractRecord.expiry_status, contract.expiry_status
        ),
        "total_value_cents": func.coalesce(
            ContractRecord.total_value_cents, contract.total_value_cents
        ),
        "average_value_cents": func.coalesce(
            ContractRecord.average_value_cents, calculate_average_value(contract)
        ),
        "is_entry_level": or_(
            ContractRecord.is_entry_level,
            literal(contract.is_entry_level, Boolean),
        ),
        "source_payload": case(
            (
                ContractRecord.source_payload == {},
                literal(
                    payload if payload is not None else {},
                    ContractRecord.source_payload.type,
                ),
            ),
            else_=ContractRecord.source_payload,
        ),
    }
    connection.execute(
        update(ContractRecord)
        .where(ContractRecord.id == contract_id)
        .values(stamp_update_time(ContractRecord, values))
    )


def stamp_update_time(
    record: type[ContractRecord] | type[ContractSeasonRecord],
    values: Mapping[str, object],
) -> dict[str, object]:
    """Add an ``updated_at`` that moves only when one of ``values`` differs."""
    changed = or_(
        *(
            getattr(record, name).is_distinct_from(value)
            for name, value in values.items()
        )
    )
    updated_at = case((changed, func.current_timestamp()), else_=record.updated_at)
    return {**values, "updated_at": updated_at}


def insert_contract(connection: Connection, context: ContractWriteContext) -> int:
    contract = context.contract
    payload = contract.source_payload
    return int(
        connection.execute(
            insert(ContractRecord)
            .values(
                player_id=context.player_id,
                signing_team_id=context.signing_team_id,
                source_id=context.source_id,
                external_id=contract.external_id,
                signed_on=contract.signed_on,
                start_season=context.start,
                end_season=context.end,
                term_years=contract.term_years,
                contract_type=contract.contract_type,
                expiry_status=contract.expiry_status,
                total_value_cents=contract.total_value_cents,
                average_value_cents=calculate_average_value(contract),
                is_entry_level=contract.is_entry_level,
                source_payload=payload if payload is not None else {},
            )
            .returning(ContractRecord.id)
        ).scalar_one()
    )


@dataclass(slots=True, kw_only=True, frozen=True)
class SeasonWrite:
    contract_id: int
    season: ContractSeason
    owning_team_id: int | None
    cap_percentage: Decimal | None
    source_code: str

    @property
    def total_cash(self) -> int | None:
        base = self.season.base_salary_cents
        bonus = self.season.signing_bonus_cents
        return base + bonus if base is not None and bonus is not None else base

    @property
    def clauses(self) -> dict[str, object]:
        return {
            "clause": self.season.clause,
            "minors_salary_cents": self.season.minors_salary_cents,
            "source": self.source_code,
        }

    @property
    def insert_values(self) -> dict[str, object]:
        return {
            "contract_id": self.contract_id,
            "season_start_year": self.season.season_start_year,
            "owning_team_id": self.owning_team_id,
            "base_salary_cents": self.season.base_salary_cents,
            "signing_bonus_cents": self.season.signing_bonus_cents,
            "performance_bonus_cents": self.season.performance_bonus_cents,
            "total_cash_cents": self.total_cash,
            "cap_hit_cents": self.season.cap_hit_cents,
            "cap_percentage": self.cap_percentage,
            "is_slide": self.season.is_slide,
            "clauses": self.clauses,
        }


def persist_season_write(
    connection: Connection,
    write: SeasonWrite,
    existing: ExistingContractSeason | None,
    summary: Counter[str],
    pending: list[dict[str, object]],
) -> None:
    if existing is None:
        pending.append(write.insert_values)
        return
    season_id, cap_hit = existing
    if cap_hit != write.season.cap_hit_cents:
        summary["reconciliation_conflicts"] += 1
        return
    record = ContractSeasonRecord
    values = {
        "owning_team_id": func.coalesce(record.owning_team_id, write.owning_team_id),
        "base_salary_cents": func.coalesce(
            record.base_salary_cents, write.season.base_salary_cents
        ),
        "signing_bonus_cents": func.coalesce(
            record.signing_bonus_cents, write.season.signing_bonus_cents
        ),
        "performance_bonus_cents": func.coalesce(
            record.performance_bonus_cents, write.season.performance_bonus_cents
        ),
        "total_cash_cents": func.coalesce(record.total_cash_cents, write.total_cash),
        "cap_percentage": func.coalesce(record.cap_percentage, write.cap_percentage),
        "clauses": case(
            (record.clauses == {}, literal(write.clauses, record.clauses.type)),
            else_=record.clauses,
        ),
        # A bound literal stops or_() folding a Python bool out of the SQL.
        "is_slide": or_(record.is_slide, literal(write.season.is_slide, Boolean)),
    }
    connection.execute(
        update(record)
        .where(record.id == season_id)
        .values(stamp_update_time(record, values))
    )
    summary["contract_seasons_updated"] += 1


def persist_contracts(
    connection: Connection,
    result: ProfileResult,
    options: HistoricalContractOptions,
    source_id: int,
    summary: Counter[str],
    *,
    preview: bool,
    context: PersistenceContext,
) -> None:
    player_id = result.candidate.player_id
    nhl_id = result.candidate.nhl_id
    assert nhl_id is not None
    contracts = result.contracts
    first_season = options.first_season
    last_season = options.last_season
    source_code = result.source_code
    persistence = context
    season_caps = persistence.season_caps
    available = set(season_caps)
    team_lookup = persistence.team_lookup
    stint_teams = (
        {} if preview else load_stint_teams(connection, (player_id,)).get(player_id, {})
    )
    targets = frozenset(result.candidate.missing_seasons)
    pending_seasons: list[dict[str, object]] = []
    for contract in normalize_contracts(contracts, nhl_id, source_code):
        seasons = tuple(
            row
            for row in contract.seasons
            if row.season_start_year in available
            and first_season - 10 <= row.season_start_year <= last_season
        )
        if len(seasons) == 0:
            summary["records_skipped"] += 1
            continue
        seasons_to_write = tuple(
            row for row in seasons if row.season_start_year in targets
        )
        if len(seasons_to_write) == 0:
            continue
        signing_team_id = team_lookup.get(_clean_text(contract.signing_team).casefold())
        resolved = resolve_contract(
            connection,
            ContractWriteContext(
                player_id=player_id,
                source_id=source_id,
                contract=contract,
                signing_team_id=signing_team_id,
                seasons=seasons,
                seasons_to_write=seasons_to_write,
            ),
            summary=summary,
            preview=preview,
        )
        if resolved is None:
            continue
        contract_id = resolved.contract_id
        existing_seasons = resolved.existing_seasons
        if preview:
            summary["contract_seasons_updated"] += sum(
                row.season_start_year in existing_seasons for row in seasons_to_write
            )
            summary["contract_seasons_created"] += sum(
                row.season_start_year not in existing_seasons
                for row in seasons_to_write
            )
            continue
        assert contract_id is not None
        for row in seasons_to_write:
            cap = season_caps[row.season_start_year]
            write = SeasonWrite(
                contract_id=contract_id,
                season=row,
                owning_team_id=resolve_team_id(
                    team_lookup, stint_teams, row.season_start_year, row.owning_team
                ),
                cap_percentage=Decimal(row.cap_hit_cents) / Decimal(cap)
                if cap not in (None, 0)
                else None,
                source_code=source_code,
            )
            persist_season_write(
                connection,
                write,
                existing_seasons.get(row.season_start_year),
                summary,
                pending_seasons,
            )
    if len(pending_seasons) > 0:
        connection.execute(
            insert(ContractSeasonRecord),
            pending_seasons,
            execution_options={"insertmanyvalues_page_size": INSERT_PAGE_SIZE},
        )
        summary["contract_seasons_created"] += len(pending_seasons)


def build_source_record_values(
    source_id: int,
    source_code: str,
    candidate: Candidate,
    payload: dict[str, object],
    raw_uri: str | None,
) -> dict[str, object]:
    """A status record for one outcome. Its hash covers the outcome, not the page."""
    encoded = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))
    return {
        "source_id": source_id,
        "entity_type": f"{source_code}_player_profile",
        "external_key": candidate.record_key,
        "payload_hash": hashlib.sha256(encoded.encode()).hexdigest(),
        "status": str(payload["status"]),
        "raw_uri": raw_uri,
    }


def save_source_records_bulk(
    connection: Connection,
    source_id: int,
    source_code: str,
    records: Iterable[tuple[Candidate, dict[str, object]]],
    *,
    raw_uris: Mapping[int, str] = MappingProxyType({}),
) -> None:
    run_id = current_run_id.get()
    values = [
        build_source_record_values(
            source_id,
            source_code,
            candidate,
            payload,
            raw_uris.get(candidate.player_id),
        )
        | {"ingestion_run_id": run_id}
        for candidate, payload in records
    ]
    if len(values) == 0:
        return
    connection.execute(
        postgresql_insert(SourceRecord).on_conflict_do_nothing(
            index_elements=[
                SourceRecord.source_id,
                SourceRecord.entity_type,
                SourceRecord.external_key,
                SourceRecord.payload_hash,
                SourceRecord.ingestion_run_id,
            ]
        ),
        values,
        execution_options={"insertmanyvalues_page_size": INSERT_PAGE_SIZE},
    )


def load_source_id(connection: Connection, source_code: str = CAPSPACE_SOURCE) -> int:
    source_id = connection.execute(
        select(DataSource.id).where(DataSource.code == source_code)
    ).scalar_one_or_none()
    if source_id is None:
        raise MissingContractSourceError(source_code=source_code)
    return int(source_id)


def count_contract_coverage(
    connection: Connection, first_season: int, last_season: int
) -> dict[str, object]:
    stat_seasons = build_stat_seasons(first_season, last_season)
    covered_season = ~build_missing_contract_predicate(stat_seasons)
    total, covered = connection.execute(
        select(func.count(), func.count().filter(covered_season)).select_from(
            stat_seasons
        )
    ).one()
    return {
        "total_player_seasons": total,
        "covered_player_seasons": covered,
        "missing_player_seasons": total - covered,
        "coverage_pct": round(covered * 100 / total, 2) if total != 0 else None,
    }


def load_current_contract_summary(*, season: int) -> dict[str, int]:
    """Stored contract seasons from ``season`` on, the last-good current snapshot."""
    statement = (
        select(
            func.count(ContractRecord.player_id.distinct()),
            func.count(ContractRecord.id.distinct()),
            func.count(),
        )
        .select_from(ContractRecord)
        .join(
            ContractSeasonRecord,
            ContractSeasonRecord.contract_id == ContractRecord.id,
        )
        .where(ContractSeasonRecord.season_start_year >= season)
    )
    with open_database_connection_transaction() as connection:
        players, contracts, contract_seasons = connection.execute(statement).one()
    return {
        "players": players,
        "contracts": contracts,
        "contract_seasons": contract_seasons,
        "cached": 1,
    }


def count_missing_by_season(
    connection: Connection, first_season: int, last_season: int
) -> dict[int, int]:
    stat_seasons = build_stat_seasons(first_season, last_season)
    season = stat_seasons.c.season_start_year
    rows = connection.execute(
        select(season, func.count())
        .where(build_missing_contract_predicate(stat_seasons))
        .group_by(season)
        .order_by(season)
    )
    return {year: count for year, count in rows}


def count_missing_by_player(
    connection: Connection, first_season: int, last_season: int
) -> list[dict[str, object]]:
    stat_seasons = build_stat_seasons(first_season, last_season)
    rows = connection.execute(
        select(Player.id, Player.first_name + " " + Player.last_name, func.count())
        .select_from(stat_seasons)
        .join(Player, Player.id == stat_seasons.c.player_id)
        .where(build_missing_contract_predicate(stat_seasons))
        .group_by(Player.id, Player.first_name, Player.last_name)
        .order_by(func.count().desc(), Player.id)
    )
    return [
        {"player_id": player_id, "player": player, "count": count}
        for player_id, player, count in rows
    ]


def select_latest_statuses(external_keys: Collection[str] | None = None) -> Select:
    """The status of the latest profile record, one row per source and player.

    ``external_keys`` limits which records are read. The row of a player is
    right only when every key the player was ever recorded under is among them.
    """
    selected = (
        true()
        if external_keys is None
        else SourceRecord.external_key.in_(external_keys)
    )
    records = (
        select(
            DataSource.code.label("source"),
            SourceRecord.external_key,
            # Rows written before the status column was used keep it in the payload.
            func.coalesce(
                SourceRecord.status, SourceRecord.payload["status"].astext
            ).label("status"),
            SourceRecord.fetched_at,
            SourceRecord.id,
        )
        .select_from(SourceRecord)
        .join(DataSource, DataSource.id == SourceRecord.source_id)
        .where(
            or_(
                (DataSource.code == ProfileSource.CAPSPACE)
                & (SourceRecord.entity_type == "capspace_player_profile"),
                (DataSource.code == ProfileSource.CAPWAGES)
                & (SourceRecord.entity_type == "capwages_player_profile"),
            ),
            selected,
        )
        .subquery()
    )
    # A player without an NHL ID is recorded under the player id. Once the
    # player has one, both keys must count as that player.
    nhl_source = aliased(DataSource)
    later_nhl_id = (
        select(PlayerExternalId.external_id)
        .join(nhl_source, nhl_source.id == PlayerExternalId.source_id)
        .where(
            nhl_source.code == "nhl",
            cast(PlayerExternalId.player_id, Text) == records.c.external_key,
            PlayerExternalId.external_id != "",
        )
        .limit(1)
        .scalar_subquery()
    )
    keyed = select(
        records,
        case(
            (
                records.c.status == ProfileStatus.NO_NHL_ID,
                func.coalesce(later_nhl_id, records.c.external_key),
            ),
            else_=records.c.external_key,
        ).label("player_key"),
    ).subquery()
    return (
        select(keyed.c.source, keyed.c.player_key, keyed.c.status)
        .distinct(keyed.c.source, keyed.c.player_key)
        .order_by(
            keyed.c.source,
            keyed.c.player_key,
            keyed.c.fetched_at.desc(),
            keyed.c.id.desc(),
        )
    )


def load_latest_statuses(
    connection: Connection, candidates: Collection[Candidate]
) -> ProfileStatuses:
    """The latest recorded status of these players; one without a record is absent."""
    record_keys = {item.record_key for item in candidates}
    # A record from before the player had an NHL ID is under the player id.
    rows = connection.execute(
        select_latest_statuses(
            record_keys | {str(item.player_id) for item in candidates}
        )
    )
    return {
        (source_code, player_key): status
        for source_code, player_key, status in rows
        if player_key in record_keys
    }


def count_source_outcomes(connection: Connection) -> dict[str, dict[str, int]]:
    """Each player once per source, under the outcome of its latest record."""
    latest = select_latest_statuses().subquery()
    rows = connection.execute(
        select(latest.c.source, latest.c.status, func.count()).group_by(
            latest.c.source, latest.c.status
        )
    )
    outcomes: dict[str, dict[str, int]] = {}
    for source_code, outcome, count in rows:
        outcomes.setdefault(source_code, {})[outcome] = count
    return outcomes


def load_coverage_report(
    *, first_season: int = DEFAULT_FIRST_SEASON, last_season: int = DEFAULT_LAST_SEASON
) -> dict[str, object]:
    if violation := find_option_violation(
        HistoricalContractOptions(first_season=first_season, last_season=last_season)
    ):
        raise violation
    with open_database_connection_transaction() as connection:
        report = count_contract_coverage(connection, first_season, last_season)
        report["missing_by_season"] = count_missing_by_season(
            connection, first_season, last_season
        )
        report["missing_by_player"] = count_missing_by_player(
            connection, first_season, last_season
        )
        report["source_outcomes"] = count_source_outcomes(connection)
    return report


@runtime_checkable
class ContractRepository(Protocol):
    def select_candidates(
        self, options: HistoricalContractOptions
    ) -> tuple[Candidate, ...]: ...

    def load_batch_inputs(
        self, candidates: tuple[Candidate, ...], options: HistoricalContractOptions
    ) -> ContractBatchInputs: ...

    def load_latest_statuses(
        self, candidates: tuple[Candidate, ...]
    ) -> ProfileStatuses: ...

    def persist_batch(
        self,
        candidates: tuple[Candidate, ...],
        results: tuple[ProfileResult, ...],
        options: HistoricalContractOptions,
        *,
        dry_run: bool,
        raw_uris: Mapping[int, str] = MappingProxyType({}),
    ) -> Mapping[str, int]: ...

    def coverage_counts(
        self, options: HistoricalContractOptions
    ) -> Mapping[str, object]: ...


@dataclass(slots=True, kw_only=True, frozen=True)
class PostgresContractRepository:
    connection: Connection

    def select_candidates(
        self, options: HistoricalContractOptions
    ) -> tuple[Candidate, ...]:
        if options.selection is CandidateSelection.CURRENT_ROSTER:
            return tuple(
                select_current_roster_candidates(
                    self.connection,
                    first_season=options.first_season,
                    last_season=options.last_season,
                    limit=options.limit,
                    player_id=options.player_id,
                    nhl_id=options.nhl_id,
                )
            )
        return tuple(
            select_candidates(
                self.connection,
                first_season=options.first_season,
                last_season=options.last_season,
                limit=options.limit,
                player_id=options.player_id,
                nhl_id=options.nhl_id,
                force=options.force,
            )
        )

    def load_batch_inputs(
        self, candidates: tuple[Candidate, ...], options: HistoricalContractOptions
    ) -> ContractBatchInputs:
        """Read what persist_batch would read, for every player in the batch."""
        context = load_persistence_context(
            self.connection, options.first_season, options.last_season
        )
        return ContractBatchInputs(
            season_caps=context.season_caps,
            team_lookup=context.team_lookup,
            stint_teams=load_stint_teams(
                self.connection, (item.player_id for item in candidates)
            ),
        )

    def load_latest_statuses(
        self, candidates: tuple[Candidate, ...]
    ) -> ProfileStatuses:
        return load_latest_statuses(self.connection, candidates)

    def persist_batch(
        self,
        candidates: tuple[Candidate, ...],
        results: tuple[ProfileResult, ...],
        options: HistoricalContractOptions,
        *,
        dry_run: bool,
        raw_uris: Mapping[int, str] = MappingProxyType({}),
    ) -> Mapping[str, int]:
        summary: Counter[str] = Counter()
        source_ids: dict[str, int] = {
            code: load_source_id(self.connection, code)
            for code in {result.source_code for result in results} | {CAPSPACE_SOURCE}
        }
        if not dry_run:
            for code, records in group_source_records(candidates, results).items():
                save_source_records_bulk(
                    self.connection,
                    source_ids[code],
                    code,
                    records,
                    raw_uris=raw_uris,
                )
        successful = tuple(
            result for result in results if result.status is ProfileStatus.SUCCEEDED
        )
        if len(successful) == 0:
            return summary
        if options.selection is CandidateSelection.CURRENT_ROSTER and not dry_run:
            ensure_seasons(
                self.connection, range(options.first_season, options.last_season + 1)
            )
        context = load_persistence_context(
            self.connection, options.first_season, options.last_season
        )
        for result in successful:
            persist_contracts(
                self.connection,
                result,
                options,
                source_ids[result.source_code],
                summary,
                preview=dry_run,
                context=context,
            )
        return summary

    def coverage_counts(
        self, options: HistoricalContractOptions
    ) -> Mapping[str, object]:
        return count_contract_coverage(
            self.connection, options.first_season, options.last_season
        )


type ContractRepositoryFactory = Callable[
    [], AbstractContextManager[ContractRepository]
]


@contextmanager
def open_contract_repository(
    *, context: DiagnosticContext | None = None
) -> Generator[ContractRepository]:
    with open_database_connection_transaction(context=context) as connection:
        yield PostgresContractRepository(connection=connection)


@dataclass(slots=True, kw_only=True, frozen=True)
class ContextualContractRepositoryFactory:
    context: DiagnosticContext | None

    def __call__(self) -> AbstractContextManager[ContractRepository]:
        return open_contract_repository(context=self.context)
