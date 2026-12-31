"""The team stint write that the NHL saves share."""

from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import func, or_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Connection

from app.db.models.players import PlayerTeamStint
from app.ingestor.pipeline.repository import STAT_PAGE_SIZE


@dataclass(slots=True, kw_only=True, frozen=True)
class NhlStint:
    """A team stint that NHL data reports, by the ids of its stored rows."""

    player_id: int
    season: int
    team_id: int
    roster_status: str | None = None


def write_nhl_stints(
    connection: Connection, nhl_id: int, stints: Sequence[NhlStint]
) -> None:
    """Insert each stint, or tag the stored one if it is untagged or derived.

    Every stint is tagged as reported by the NHL source. A stint that a source
    already reported is left as it is, so saving the same data again writes
    nothing. A stored stint keeps its roster status and dates.
    """
    if len(stints) == 0:
        return
    table = PlayerTeamStint.metadata.tables[PlayerTeamStint.__tablename__]
    identity = next(
        index
        for index in table.indexes
        if index.name == "player_team_stints_identity_idx"
    )
    statement = insert(PlayerTeamStint)
    connection.execute(
        statement.on_conflict_do_update(
            index_elements=list(identity.expressions),
            set_={
                "source_id": statement.excluded.source_id,
                "is_derived": statement.excluded.is_derived,
                "updated_at": func.current_timestamp(),
            },
            where=or_(PlayerTeamStint.source_id.is_(None), PlayerTeamStint.is_derived),
        ).inline(),  # A single row would otherwise ask for its id back.
        [
            {
                "player_id": stint.player_id,
                "season_start_year": stint.season,
                "team_id": stint.team_id,
                "roster_status": stint.roster_status,
                "source_id": nhl_id,
                "is_derived": False,
            }
            for stint in stints
        ],
        execution_options={"insertmanyvalues_page_size": STAT_PAGE_SIZE},
    )
