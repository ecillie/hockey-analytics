"""Source file adapters and typed PostgreSQL persistence helpers."""

from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractContextManager
import json
from pathlib import Path

from sqlalchemy import case, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Connection

from app.db.models.base import Base
from app.db.models.ingestion import DataSource, Season
from app.db.models.players import Player as PlayerRecord, PlayerExternalId
from app.db.models.teams import Team as TeamRecord
from app.ingestor.pipeline.errors import PayloadViolation
from app.ingestor.pipeline.domain import (
    Player,
    StatLayout,
    StatRow,
    Team,
    select_stat_layout,
)
from app.ingestor.pipeline.util import (
    split_name,
    parse_team_abbreviation,
    parse_csv,
)


type ConnectionTransactionFactory = Callable[[], AbstractContextManager[Connection]]
type StatSqlValue = int | float | str | dict[str, object] | None
type StatSqlRow = dict[str, StatSqlValue]

# Rows per statement for season and team writes.
INSERT_PAGE_SIZE = 100
# Rows per statement for stat and stint writes.
STAT_PAGE_SIZE = 1000


def read_csv(path: Path) -> list[dict[str, object]]:
    with path.open(newline="", encoding="utf-8-sig") as handle:
        return parse_csv(handle.read(), source=str(path))


def load_source_ids(connection: Connection) -> dict[str, int]:
    rows = connection.execute(select(DataSource.code, DataSource.id))
    return {code: source_id for code, source_id in rows}


def load_team_ids(connection: Connection) -> dict[str, int]:
    rows = connection.execute(select(TeamRecord.abbreviation, TeamRecord.id))
    return {abbr: team_id for abbr, team_id in rows}


def ensure_seasons(connection: Connection, years: Iterable[int]) -> None:
    rows = [
        {
            "start_year": year,
            "end_year": year + 1,
            "label": f"{year}-{str(year + 1)[-2:]}",
        }
        for year in sorted(set(years))
    ]
    if len(rows) > 0:
        connection.execute(
            insert(Season).on_conflict_do_nothing(index_elements=[Season.start_year]),
            rows,
            execution_options={"insertmanyvalues_page_size": INSERT_PAGE_SIZE},
        )


def link_external_id(
    connection: Connection,
    player_id: int,
    source_id: int,
    external_id: str,
    name: str,
    slug: str | None = None,
) -> None:
    statement = insert(PlayerExternalId).values(
        player_id=player_id,
        source_id=source_id,
        external_id=external_id,
        source_slug=slug,
        source_name=name,
    )
    incoming = statement.excluded
    connection.execute(
        statement.on_conflict_do_update(
            index_elements=[PlayerExternalId.source_id, PlayerExternalId.external_id],
            set_={
                "source_slug": func.coalesce(
                    incoming.source_slug, PlayerExternalId.source_slug
                ),
                "source_name": incoming.source_name,
                "updated_at": func.current_timestamp(),
            },
        )
    )


def ensure_teams(
    connection: Connection,
    abbreviations: Iterable[object],
    details: Mapping[str, Team] | None = None,
) -> dict[str, int]:
    details = {} if details is None else details
    rows = []
    normalized = {
        abbreviation
        for item in abbreviations
        if (abbreviation := parse_team_abbreviation(item)) is not None
    }
    for abbreviation in sorted(normalized):
        team = details.get(abbreviation, Team(abbreviation=abbreviation))
        name = abbreviation if team.name is None or team.name == "" else team.name
        rows.append(
            {
                "abbreviation": abbreviation,
                "name": name,
                "city": team.city,
                "nhl_team_id": team.nhl_team_id,
                "nhl_franchise_id": team.nhl_franchise_id,
            }
        )
    if len(rows) > 0:
        statement = insert(TeamRecord)
        incoming = statement.excluded
        connection.execute(
            statement.on_conflict_do_update(
                index_elements=[TeamRecord.abbreviation],
                set_={
                    "name": case(
                        (incoming.name == incoming.abbreviation, TeamRecord.name),
                        else_=incoming.name,
                    ),
                    "city": func.coalesce(incoming.city, TeamRecord.city),
                    "nhl_team_id": func.coalesce(
                        incoming.nhl_team_id, TeamRecord.nhl_team_id
                    ),
                    "nhl_franchise_id": func.coalesce(
                        incoming.nhl_franchise_id, TeamRecord.nhl_franchise_id
                    ),
                    "updated_at": func.current_timestamp(),
                },
            ),
            rows,
            execution_options={"insertmanyvalues_page_size": INSERT_PAGE_SIZE},
        )
    return load_team_ids(connection)


def upsert_player(connection: Connection, source_id: int, player: Player) -> int:
    player_id = connection.execute(
        select(PlayerExternalId.player_id).where(
            PlayerExternalId.source_id == source_id,
            PlayerExternalId.external_id == player.external_id,
        )
    ).scalar_one_or_none()
    # split_name gives a blank name the last name "Unknown", which is only for inserts.
    first_name, last_name = (
        split_name(player.name) if player.name.strip() != "" else ("", "")
    )
    if player_id is not None:
        connection.execute(
            update(PlayerRecord)
            .where(PlayerRecord.id == player_id)
            .values(
                first_name=func.coalesce(
                    first_name if first_name != "" else None, PlayerRecord.first_name
                ),
                last_name=func.coalesce(
                    last_name if last_name != "" else None, PlayerRecord.last_name
                ),
                birth_date=func.coalesce(player.birth_date, PlayerRecord.birth_date),
                primary_position=func.coalesce(
                    player.position, PlayerRecord.primary_position
                ),
                shoots_catches=func.coalesce(
                    player.shoots_catches, PlayerRecord.shoots_catches
                ),
                nationality=func.coalesce(player.nationality, PlayerRecord.nationality),
                updated_at=func.current_timestamp(),
            )
        )
        return player_id
    player_id = connection.execute(
        insert(PlayerRecord)
        .values(
            first_name=first_name if first_name != "" else "Unknown",
            last_name=last_name if last_name != "" else "Unknown",
            birth_date=player.birth_date,
            primary_position=player.position,
            shoots_catches=player.shoots_catches,
            nationality=player.nationality,
        )
        .returning(PlayerRecord.id)
    ).scalar_one()
    connection.execute(
        insert(PlayerExternalId).values(
            player_id=player_id,
            source_id=source_id,
            external_id=player.external_id,
            source_slug=player.source_slug,
            source_name=player.name,
        )
    )
    return player_id


def resolve_nhl_player(
    connection: Connection, nhl_id: int, moneypuck_id: int, row: StatRow
) -> int:
    found = connection.execute(
        select(PlayerExternalId.player_id)
        .where(
            PlayerExternalId.source_id.in_((nhl_id, moneypuck_id)),
            PlayerExternalId.external_id == row.external_id,
        )
        .order_by((PlayerExternalId.source_id == nhl_id).desc())
        .limit(1)
    ).scalar_one_or_none()
    player_id = (
        found
        if found is not None
        else upsert_player(
            connection,
            nhl_id,
            Player(
                external_id=row.external_id,
                name=row.name,
                position=row.position,
                shoots_catches=row.shoots_catches,
            ),
        )
    )
    link_external_id(connection, player_id, nhl_id, row.external_id, row.name)
    return player_id


def write_stats(
    connection: Connection,
    layout: StatLayout,
    source_id: int,
    values: tuple[StatSqlRow, ...],
) -> tuple[int, int]:
    table = Base.metadata.tables[layout.table]
    # The grain index is the only unique index, so it supplies the conflict target.
    (grain,) = (index for index in table.indexes if index.unique)
    tail = (
        ("extra_metrics", "source_row_hash")
        if layout.advanced
        else ("source_row_hash",)
    )
    mutable = tuple(spec.column for spec in layout.metrics) + tail
    count = (
        select(func.count()).select_from(table).where(table.c.source_id == source_id)
    )
    before = connection.execute(count).scalar_one()
    if len(values) > 0:
        statement = insert(table)
        updates = {column: statement.excluded[column] for column in mutable}
        connection.execute(
            statement.on_conflict_do_update(
                index_elements=list(grain.expressions),
                set_={**updates, "updated_at": func.current_timestamp()},
            ),
            list(values),
            execution_options={"insertmanyvalues_page_size": STAT_PAGE_SIZE},
        )
    created = connection.execute(count).scalar_one() - before
    return created, len(values) - created


def require_extra_metrics(row: StatRow) -> str:
    """Return the metrics document every advanced stat row has to carry."""
    if row.extra_metrics_json is None:
        raise PayloadViolation(
            source="MoneyPuck",
            reason=(
                f"advanced stat row for player {row.external_id} in season "
                f"{row.season} has no extra_metrics_json"
            ),
        )
    return row.extra_metrics_json


def build_grain_key(values: StatSqlRow, *, advanced: bool) -> tuple[StatSqlValue, ...]:
    """Identify the stored row a set of stat values writes to."""
    columns = (
        "player_id",
        "season_start_year",
        "team_id",
        "stat_scope",
        "situation" if advanced else "game_type",
        "source_id",
    )
    return tuple(values[column] for column in columns)


def build_stat_values(
    row: StatRow,
    player_id: int,
    team_ids: Mapping[str, int],
    source_id: int,
    *,
    advanced: bool,
) -> StatSqlRow:
    team_id = team_ids.get(row.teams[0]) if len(row.teams) == 1 else None
    layout = select_stat_layout(row.kind, advanced=advanced)
    values: StatSqlRow = {
        "player_id": player_id,
        "season_start_year": row.season,
        "team_id": team_id,
        "stat_scope": "TEAM" if team_id is not None else "TOTAL",
        "situation" if advanced else "game_type": (
            row.situation if advanced else row.game_type
        ),
        "source_id": source_id,
        **{
            spec.column: metric
            for spec, metric in zip(layout.metrics, row.metrics, strict=True)
        },
        "source_row_hash": row.source_row_hash,
    }
    if advanced:
        values["extra_metrics"] = json.loads(require_extra_metrics(row))
    return values
