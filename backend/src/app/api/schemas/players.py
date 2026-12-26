"""Player schemas."""

from datetime import date
from enum import StrEnum
from typing import Literal

from app.api.schemas.common import ApiModel, Pagination
from app.api.schemas.teams import RosterStatus, TeamSummary


class Position(StrEnum):
    C = "C"
    LW = "LW"
    RW = "RW"
    D = "D"
    G = "G"
    F = "F"


class PlayerIdentity(ApiModel):
    id: int
    firstName: str
    lastName: str
    fullName: str
    birthDate: date | None
    age: int | None
    primaryPosition: Position | None
    shootsCatches: Literal["L", "R"] | None
    nationality: str | None
    active: bool
    rosterStatus: RosterStatus
    team: TeamSummary | None


class PlayerSummary(PlayerIdentity):
    season: int
    gamesPlayed: int | None
    goals: int | None
    assists: int | None
    points: int | None
    toiSeconds: int | None
    gameScore: float | None
    gameScorePer60: float | None
    hockeyValue: float | None
    projectedNextSeasonHockeyValue: float | None
    capHitCents: int | None


class TraditionalSkaterStats(ApiModel):
    gamesPlayed: int | None
    goals: int | None
    assists: int | None
    points: int | None
    plusMinus: int | None
    penaltyMinutes: int | None
    powerPlayGoals: int | None
    powerPlayPoints: int | None
    shortHandedGoals: int | None
    shots: int | None
    shootingPercentage: float | None


class AdvancedSkaterStats(ApiModel):
    situation: str
    iceTimeSeconds: int | None
    shifts: int | None
    gameScore: float | None
    gameScorePer60: float | None
    individualExpectedGoals: float | None
    expectedGoalsPer60: float | None
    onIceExpectedGoalsPercentage: float | None
    takeaways: int | None
    giveaways: int | None
    shotsBlocked: int | None
    penalties: int | None
    penaltiesDrawn: int | None


class GoalieStats(ApiModel):
    gamesPlayed: int | None
    wins: int | None
    losses: int | None
    overtimeLosses: int | None
    shotsAgainst: int | None
    saves: int | None
    savePercentage: float | None
    goalsAgainstAverage: float | None
    shutouts: int | None
    timeOnIceSeconds: int | None
    expectedGoalsAgainst: float | None
    goalsSavedAboveExpected: float | None


class PlayerStats(ApiModel):
    playerId: int
    season: int
    team: TeamSummary | None
    traditional: TraditionalSkaterStats | None
    advanced: AdvancedSkaterStats | None
    goalie: GoalieStats | None


class SeasonHistoryRow(ApiModel):
    season: int
    team: TeamSummary | None
    gamesPlayed: int | None
    goals: int | None
    assists: int | None
    points: int | None
    gameScorePer60: float | None
    hockeyValue: float | None


class HockeyValue(ApiModel):
    playerId: int
    season: int
    hockeyValue: float | None
    projectedNextSeasonHockeyValue: float | None
    gameScorePer60AboveReplacement: float | None
    toiHours: float | None
    modelVersion: str | None


class HockeyValueHistoryPoint(ApiModel):
    season: int
    hockeyValue: float | None


class PaginatedPlayers(ApiModel):
    data: list[PlayerSummary]
    pagination: Pagination


class TeamRosterResponse(ApiModel):
    team: TeamSummary
    season: int
    status: RosterStatus | None
    players: list[PlayerSummary]
