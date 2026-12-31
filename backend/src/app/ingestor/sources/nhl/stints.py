"""The team stint write that the NHL saves share."""

from sqlalchemy import func, or_
from sqlalchemy.dialects.postgresql import Insert, insert

from app.db.models.players import PlayerTeamStint


def build_stint_upsert() -> Insert:
    """Insert a stint, or tag the stored one if it is untagged or derived.

    Rows supply ``source_id`` and ``is_derived``. A stint that a source already
    reported is left as it is, so saving the same data again writes nothing.
    """
    table = PlayerTeamStint.metadata.tables[PlayerTeamStint.__tablename__]
    identity = next(
        index
        for index in table.indexes
        if index.name == "player_team_stints_identity_idx"
    )
    statement = insert(PlayerTeamStint)
    return statement.on_conflict_do_update(
        index_elements=list(identity.expressions),
        set_={
            "source_id": statement.excluded.source_id,
            "is_derived": statement.excluded.is_derived,
            "updated_at": func.current_timestamp(),
        },
        where=or_(PlayerTeamStint.source_id.is_(None), PlayerTeamStint.is_derived),
    )
