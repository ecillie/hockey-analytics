"""Source file adapters and typed PostgreSQL persistence helpers."""

from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractContextManager
import json

from sqlalchemy import ColumnElement, bindparam, case, func, select, update
from sqlalchemy.dialects.postgresql import Insert, insert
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
)


type ConnectionTransactionFactory = Callable[[], AbstractContextManager[Connection]]
type StatSqlValue = int | float | str | dict[str, object] | None
type StatSqlRow = dict[str, StatSqlValue]

# Rows per statement for season and team writes.
INSERT_PAGE_SIZE = 100
# Rows per statement for stat and stint writes.
STAT_PAGE_SIZE = 1000


def load_source_ids(connection: Connection) -> dict[str, int]:
    rows = connection.execute(select(DataSource.code, DataSource.id))
    return {code: source_id for code, source_id in rows}


def load_team_ids(
    connection: Connection, *conditions: ColumnElement[bool]
) -> dict[str, int]:
    """Team id by abbreviation, of the teams that meet every condition given."""
    rows = connection.execute(
        select(TeamRecord.abbreviation, TeamRecord.id).where(*conditions)
    )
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
    connection.execute(
        replace_link_on_conflict(
            insert(PlayerExternalId).values(
                player_id=player_id,
                source_id=source_id,
                external_id=external_id,
                source_slug=slug,
                source_name=name,
            )
        )
    )


def replace_link_on_conflict(statement: Insert) -> Insert:
    incoming = statement.excluded
    return statement.on_conflict_do_update(
        index_elements=[PlayerExternalId.source_id, PlayerExternalId.external_id],
        set_={
            "source_slug": func.coalesce(
                incoming.source_slug, PlayerExternalId.source_slug
            ),
            "source_name": incoming.source_name,
            "updated_at": func.current_timestamp(),
        },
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


def upsert_player(
    connection: Connection,
    source_id: int,
    player: Player,
    *,
    keep_last_name_for_one_word: bool = False,
) -> int:
    player_id = connection.execute(
        select(PlayerExternalId.player_id).where(
            PlayerExternalId.source_id == source_id,
            PlayerExternalId.external_id == player.external_id,
        )
    ).scalar_one_or_none()
    if player_id is not None:
        update_players(
            connection,
            ((player_id, player),),
            keep_last_name_for_one_word=keep_last_name_for_one_word,
        )
        return player_id
    first_name, last_name = split_known_name(player.name)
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


def update_players(
    connection: Connection,
    players: Iterable[tuple[int, Player]],
    *,
    keep_last_name_for_one_word: bool = False,
) -> None:
    """Update stored players in the given order, keeping values the feed lacks."""
    rows = []
    for player_id, player in players:
        first_name, last_name = split_known_name(player.name)
        if keep_last_name_for_one_word and is_one_word_name(player.name):
            # The last name split from one word is only a placeholder.
            last_name = ""
        rows.append(
            {
                "stored_id": player_id,
                "new_first_name": first_name if first_name != "" else None,
                "new_last_name": last_name if last_name != "" else None,
                "new_birth_date": player.birth_date,
                "new_position": player.position,
                "new_shoots_catches": player.shoots_catches,
                "new_nationality": player.nationality,
            }
        )
    if len(rows) == 0:
        return
    connection.execute(
        update(PlayerRecord)
        .where(PlayerRecord.id == bindparam("stored_id"))
        .values(
            first_name=func.coalesce(
                bindparam("new_first_name"), PlayerRecord.first_name
            ),
            last_name=func.coalesce(bindparam("new_last_name"), PlayerRecord.last_name),
            birth_date=func.coalesce(
                bindparam("new_birth_date"), PlayerRecord.birth_date
            ),
            primary_position=func.coalesce(
                bindparam("new_position"), PlayerRecord.primary_position
            ),
            shoots_catches=func.coalesce(
                bindparam("new_shoots_catches"), PlayerRecord.shoots_catches
            ),
            nationality=func.coalesce(
                bindparam("new_nationality"), PlayerRecord.nationality
            ),
            updated_at=func.current_timestamp(),
        ),
        rows,
    )


def split_known_name(name: str) -> tuple[str, str]:
    """Split a name, leaving both parts empty when the feed name is blank."""
    # An insert fills "Unknown" into the empty parts itself; split_name's placeholder
    # would overwrite a stored last name on update.
    return split_name(name) if name.strip() != "" else ("", "")


def is_one_word_name(name: str) -> bool:
    """Tell a lone word from a "Last, First" form, which may leave a part empty."""
    return "," not in name and len(name.split()) == 1


def resolve_nhl_players(
    connection: Connection,
    nhl_id: int,
    moneypuck_id: int,
    profiles: Mapping[str, StatRow],
) -> dict[str, int]:
    """Return the player id of each NHL external id, storing players and links.

    Works on the whole batch: SQLAlchemy recompiles a PostgreSQL upsert on every
    execution, so one statement per player is slow.
    """
    if len(profiles) == 0:
        return {}
    links = connection.execute(
        select(PlayerExternalId.external_id, PlayerExternalId.player_id)
        .where(
            PlayerExternalId.source_id.in_((nhl_id, moneypuck_id)),
            PlayerExternalId.external_id.in_(tuple(profiles)),
        )
        # The NHL link comes last, so it wins over the MoneyPuck one.
        .order_by(PlayerExternalId.source_id == nhl_id)
    )
    found = {external_id: player_id for external_id, player_id in links}
    missing = tuple(row for key, row in profiles.items() if key not in found)
    created = insert_linked_players(
        connection,
        nhl_id,
        tuple(
            Player(
                external_id=row.external_id,
                name=row.name,
                position=row.position,
                shoots_catches=row.shoots_catches,
            )
            for row in missing
        ),
    )
    existing = [
        {
            "player_id": found[external_id],
            "source_id": nhl_id,
            "external_id": external_id,
            "source_name": row.name,
        }
        for external_id, row in profiles.items()
        if external_id in found
    ]
    if len(existing) > 0:
        connection.execute(
            replace_link_on_conflict(insert(PlayerExternalId)),
            existing,
            execution_options={"insertmanyvalues_page_size": STAT_PAGE_SIZE},
        )
    return found | created


def insert_linked_players(
    connection: Connection, source_id: int, players: tuple[Player, ...]
) -> dict[str, int]:
    """Store players that have no link yet, and link each to the source."""
    if len(players) == 0:
        return {}
    rows = []
    for player in players:
        first_name, last_name = split_known_name(player.name)
        rows.append(
            {
                "first_name": first_name if first_name != "" else "Unknown",
                "last_name": last_name if last_name != "" else "Unknown",
                "birth_date": player.birth_date,
                "primary_position": player.position,
                "shoots_catches": player.shoots_catches,
                "nationality": player.nationality,
            }
        )
    player_ids = connection.execute(
        insert(PlayerRecord).returning(PlayerRecord.id, sort_by_parameter_order=True),
        rows,
        execution_options={"insertmanyvalues_page_size": STAT_PAGE_SIZE},
    ).scalars()
    created = {
        player.external_id: player_id
        for player, player_id in zip(players, player_ids, strict=True)
    }
    # No conflict clause: a link committed after the batch lookup fails the run.
    connection.execute(
        insert(PlayerExternalId),
        [
            {
                "player_id": created[player.external_id],
                "source_id": source_id,
                "external_id": player.external_id,
                "source_slug": player.source_slug,
                "source_name": player.name,
            }
            for player in players
        ],
        execution_options={"insertmanyvalues_page_size": STAT_PAGE_SIZE},
    )
    return created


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
