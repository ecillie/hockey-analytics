"""Season, search and league overview schemas."""

from app.api.schemas.common import ApiModel
from app.api.schemas.players import PlayerIdentity, PlayerSummary
from app.api.schemas.teams import TeamSummary


class AvailableSeason(ApiModel):
    startYear: int
    endYear: int
    label: str
    salaryCapCents: int | None


class SeasonInfo(ApiModel):
    currentSeason: int
    availableSeasons: list[AvailableSeason]


class SearchResponse(ApiModel):
    players: list[PlayerIdentity]
    teams: list[TeamSummary]


class LeagueOverview(ApiModel):
    players: int
    goals: int
    gamesPlayed: int
    averageHockeyValue: float | None


class OverviewLeaders(ApiModel):
    hockeyValue: list[PlayerSummary]
    points: list[PlayerSummary]
    goals: list[PlayerSummary]
    gameScorePer60: list[PlayerSummary]


class OverviewResponse(ApiModel):
    season: int
    league: LeagueOverview
    leaders: OverviewLeaders
