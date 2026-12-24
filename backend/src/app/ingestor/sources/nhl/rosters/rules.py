"""Roster fetch options and immutable roster snapshots."""

from dataclasses import dataclass
from app.ingestor.pipeline.domain import RosterPlayer, Team


@dataclass(slots=True, kw_only=True, frozen=True)
class NhlRosterOptions:
    season: int
    minimum_teams: int = 30
    minimum_active_players: int = 500


@dataclass(slots=True, kw_only=True, frozen=True)
class NhlRosterSnapshot:
    season: int
    teams: tuple[Team, ...]
    players: tuple[RosterPlayer, ...]
