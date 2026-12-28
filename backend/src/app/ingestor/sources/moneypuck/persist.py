"""Atomic MoneyPuck identity and advanced-stat persistence."""

from collections.abc import Mapping
from dataclasses import dataclass
from itertools import batched
from sqlalchemy import (
    Text,
    column,
    delete,
    func,
    select,
    tuple_,
    update,
    values as sql_values,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Connection

from app.db.models.base import Base
from app.db.models.players import PlayerExternalId
from app.ingestor.pipeline.domain import (
    MoneyPuckSummary,
    Player,
    PlayerKind,
    StatLayout,
    StatRow,
    WriteCounts,
)
from app.ingestor.pipeline.domain import select_stat_layout
from app.ingestor.sources.moneypuck.rules import (
    MoneyPuckSnapshot,
    build_report_source,
)
from app.ingestor.pipeline.repository import (
    ConnectionTransactionFactory,
    load_source_ids,
    ensure_teams,
    insert_linked_players,
    replace_link_on_conflict,
    update_players,
    STAT_PAGE_SIZE,
    StatSqlRow,
    build_stat_values,
    build_grain_key,
    require_extra_metrics,
    write_stats,
)

# A broken download can skip thousands of rows; the run record keeps a sample.
STORED_SKIP_REASONS = 20
# MoneyPuck supplies regular-season figures only.
REGULAR_SEASON = 2


def load_moneypuck_links(
    connection: Connection,
    moneypuck_id: int,
    nhl_id: int,
    external_ids: tuple[str, ...],
) -> dict[tuple[int, str], int]:
    """Return the linked player of each (source id, external id)."""
    links = connection.execute(
        select(
            PlayerExternalId.source_id,
            PlayerExternalId.external_id,
            PlayerExternalId.player_id,
        ).where(
            PlayerExternalId.source_id.in_((moneypuck_id, nhl_id)),
            PlayerExternalId.external_id.in_(external_ids),
        )
    )
    return {
        (source_id, external_id): player_id
        for source_id, external_id, player_id in links
    }


def refresh_link_names(
    connection: Connection, moneypuck_id: int, names: tuple[tuple[str, str], ...]
) -> None:
    """Store the new source name on each (external id, name) link that differs."""
    for page in batched(names, STAT_PAGE_SIZE):
        incoming = sql_values(
            column("external_id", Text), column("source_name", Text), name="incoming"
        ).data(list(page))
        connection.execute(
            update(PlayerExternalId)
            .where(
                PlayerExternalId.source_id == moneypuck_id,
                PlayerExternalId.external_id == incoming.c.external_id,
                PlayerExternalId.source_name.is_distinct_from(incoming.c.source_name),
            )
            .values(
                source_name=incoming.c.source_name,
                updated_at=func.current_timestamp(),
            )
        )


def find_players_with_newer_stats(
    connection: Connection, moneypuck_id: int, seasons: Mapping[int, int]
) -> frozenset[int]:
    """Return the players with a stored MoneyPuck row after their given season."""
    newer: set[int] = set()
    for kind in PlayerKind:
        table = Base.metadata.tables[select_stat_layout(kind, advanced=True).table]
        for page in batched(seasons, STAT_PAGE_SIZE):
            stored = connection.execute(
                select(table.c.player_id, func.max(table.c.season_start_year))
                .where(table.c.source_id == moneypuck_id, table.c.player_id.in_(page))
                .group_by(table.c.player_id)
            )
            newer.update(
                player_id for player_id, season in stored if season > seasons[player_id]
            )
    return frozenset(newer)


def resolve_moneypuck_players(
    connection: Connection,
    moneypuck_id: int,
    nhl_id: int,
    profiles: Mapping[str, StatRow],
) -> dict[str, int]:
    """Return the player id of each MoneyPuck id, storing players and links.

    Works on the whole batch: SQLAlchemy recompiles a PostgreSQL upsert on every
    execution, so one statement per player is slow. A player with a stored row
    newer than the profile keeps the stored name and position.
    """
    if len(profiles) == 0:
        return {}
    players = load_moneypuck_links(connection, moneypuck_id, nhl_id, tuple(profiles))
    found = {
        external_id: players[moneypuck_id, external_id]
        for external_id in profiles
        if (moneypuck_id, external_id) in players
    }
    refresh_link_names(
        connection,
        moneypuck_id,
        tuple((external_id, profiles[external_id].name) for external_id in found),
    )
    # A player already known only by its NHL id gets the MoneyPuck id too.
    nhl_only = [
        {
            "player_id": players[nhl_id, external_id],
            "source_id": moneypuck_id,
            "external_id": external_id,
            "source_name": row.name,
        }
        for external_id, row in profiles.items()
        if external_id not in found and (nhl_id, external_id) in players
    ]
    if len(nhl_only) > 0:
        attached = connection.execute(
            replace_link_on_conflict(insert(PlayerExternalId)).returning(
                PlayerExternalId.external_id, PlayerExternalId.player_id
            ),
            nhl_only,
            execution_options={"insertmanyvalues_page_size": STAT_PAGE_SIZE},
        )
        found.update({external_id: player_id for external_id, player_id in attached})
    incoming = {
        external_id: Player(
            external_id=external_id, name=row.name, position=row.position
        )
        for external_id, row in profiles.items()
    }
    newer = find_players_with_newer_stats(
        connection,
        moneypuck_id,
        {player_id: profiles[key].season for key, player_id in found.items()},
    )
    update_players(
        connection,
        (
            (found[external_id], player)
            for external_id, player in incoming.items()
            if external_id in found and found[external_id] not in newer
        ),
    )
    created = insert_linked_players(
        connection,
        moneypuck_id,
        tuple(
            player
            for external_id, player in incoming.items()
            if external_id not in found
        ),
    )
    return found | created


def find_protected_players(
    connection: Connection,
    moneypuck_id: int,
    nhl_id: int,
    snapshot: MoneyPuckSnapshot,
    kind: PlayerKind,
    player_ids: Mapping[str, int],
) -> frozenset[int] | None:
    """Return the players of one kind whose stored rows must all be kept.

    A skipped row may be the one that supplies a stored row, so nothing is
    removed for its player, even one known only by a stored link because this
    snapshot has no good row under that id. None means a skipped row names no
    player, and then nothing of this kind may be removed.
    """
    source = build_report_source(kind)
    skipped = {
        skip.player_id
        for report in snapshot.quality
        if report.source == source
        for skip in report.skipped
    }
    if None in skipped:
        return None
    named = {found for found in skipped if found is not None}
    links = load_moneypuck_links(
        connection, moneypuck_id, nhl_id, tuple(named - player_ids.keys())
    )
    # The MoneyPuck link wins over the NHL one, as when players are resolved.
    linked = {
        external_id: player_id
        for source in (nhl_id, moneypuck_id)
        for (source_id, external_id), player_id in links.items()
        if source_id == source
    }
    known = {**linked, **player_ids}
    return frozenset(known[found] for found in named if found in known)


def delete_stale_rows(
    connection: Connection,
    layout: StatLayout,
    source_id: int,
    values: tuple[StatSqlRow, ...],
    protected: frozenset[int],
) -> int:
    """Delete the source's rows that this write's team rows leave out of date.

    Where the write holds a team row for a player, season and situation, a stored
    row for another team, or a total, that the write does not also hold is stale:
    the API prefers a total, and advanced figures of several teams are summed.
    """
    supplied: dict[tuple[object, ...], set[tuple[object, object]]] = {}
    for value in values:
        key = (value["player_id"], value["season_start_year"], value["situation"])
        supplied.setdefault(key, set()).add((value["team_id"], value["stat_scope"]))
    keys = tuple(
        key
        for key, rows in supplied.items()
        if key[0] not in protected and any(scope == "TEAM" for _, scope in rows)
    )
    table = Base.metadata.tables[layout.table]
    grain = tuple_(table.c.player_id, table.c.season_start_year, table.c.situation)
    stale: list[int] = []
    for page in batched(keys, STAT_PAGE_SIZE):
        stored = connection.execute(
            select(
                table.c.id,
                table.c.player_id,
                table.c.season_start_year,
                table.c.situation,
                table.c.team_id,
                table.c.stat_scope,
            ).where(
                table.c.source_id == source_id,
                table.c.game_type == REGULAR_SEASON,
                grain.in_(page),
            )
        )
        stale.extend(
            row_id
            for row_id, player_id, season, situation, team_id, scope in stored
            if (team_id, scope) not in supplied[player_id, season, situation]
        )
    for page in batched(stale, STAT_PAGE_SIZE):
        connection.execute(delete(table).where(table.c.id.in_(page)))
    return len(stale)


@dataclass(slots=True, kw_only=True, frozen=True)
class PostgresMoneyPuckRepository:
    transaction: ConnectionTransactionFactory

    def persist(self, snapshot: MoneyPuckSnapshot) -> MoneyPuckSummary:
        for row in snapshot.rows:
            require_extra_metrics(row)
        with self.transaction() as connection:
            sources = load_source_ids(connection)
            source_id, nhl_id = sources["moneypuck"], sources["nhl"]
            team_ids = ensure_teams(
                connection, (team for row in snapshot.rows for team in row.teams)
            )
            latest: dict[str, StatRow] = {}
            for row in snapshot.rows:
                if (
                    row.external_id not in latest
                    or row.season >= latest[row.external_id].season
                ):
                    latest[row.external_id] = row
            player_ids = resolve_moneypuck_players(
                connection, source_id, nhl_id, latest
            )
            counts: dict[PlayerKind, int] = {}
            created = updated = removed = 0
            for kind in PlayerKind:
                incoming = (
                    build_stat_values(
                        row,
                        player_ids[row.external_id],
                        team_ids,
                        source_id,
                        advanced=True,
                    )
                    for row in snapshot.rows
                    if row.kind == kind
                )
                by_grain = {
                    build_grain_key(value, advanced=True): value for value in incoming
                }
                values = tuple(by_grain.values())
                layout = select_stat_layout(kind, advanced=True)
                protected = find_protected_players(
                    connection, source_id, nhl_id, snapshot, kind, player_ids
                )
                # Before the write, which counts the source's rows around itself.
                if protected is not None:
                    removed += delete_stale_rows(
                        connection, layout, source_id, values, protected
                    )
                new, changed = write_stats(connection, layout, source_id, values)
                created += new
                updated += changed
                counts[kind] = len(values)
        skipped = tuple(skip for report in snapshot.quality for skip in report.skipped)
        return MoneyPuckSummary(
            players=len(player_ids),
            skater=counts[PlayerKind.SKATER],
            goalie=counts[PlayerKind.GOALIE],
            counts=WriteCounts(
                records_read=sum(report.records_read for report in snapshot.quality),
                records_created=created,
                records_updated=updated,
                records_skipped=len(skipped)
                + sum(report.duplicate_records for report in snapshot.quality),
            ),
            skip_reasons=tuple(
                f"{skip.source} line {skip.line}: {skip.reason}"
                for skip in skipped[:STORED_SKIP_REASONS]
            ),
            stale_rows_removed=removed,
        )
