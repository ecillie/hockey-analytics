"""Roster payload parsing into team and player rows."""

from app.ingestor.pipeline.domain import Player, RosterPlayer, Team
from app.ingestor.pipeline.schemas import Roster, Standings
from app.ingestor.pipeline.util import (
    normalize_nationality,
    normalize_position,
)


def parse_standings_teams(standings: Standings) -> tuple[Team, ...]:
    return tuple(
        Team(
            abbreviation=row.teamAbbrev,
            name=row.teamName,
            city=row.placeName,
        )
        for row in standings.standings
    )


def parse_roster_players(roster: Roster, *, team: str) -> tuple[RosterPlayer, ...]:
    groups = (
        (False, roster.forwards),
        (False, roster.defensemen),
        (True, roster.goalies),
    )
    return tuple(
        RosterPlayer(
            team=team,
            birth_country=row.birthCountry,
            player=Player(
                external_id=str(row.id),
                name=extract_roster_player_name(row.firstName, row.lastName),
                birth_date=row.birthDate.isoformat()
                if row.birthDate is not None
                else None,
                position=normalize_position(row.positionCode, goalie),
                shoots_catches=row.shootsCatches,
                nationality=normalize_nationality(row.birthCountry),
            ),
        )
        for goalie, group in groups
        for row in group
    )


def extract_roster_player_name(first_name: str | None, last_name: str | None) -> str:
    first = "" if first_name is None else first_name
    last = "" if last_name is None else last_name
    return f"{first} {last}".strip()
