"""Team schemas."""

from enum import StrEnum
from typing import Literal

from app.api.schemas.common import ApiModel


class RosterStatus(StrEnum):
    ACTIVE = "ACTIVE"
    MINORS = "MINORS"
    LTIR = "LTIR"
    UNKNOWN = "UNKNOWN"


class TeamSummary(ApiModel):
    id: int
    nhlTeamId: int | None
    abbreviation: str
    name: str
    city: str | None
    active: bool


class Team(TeamSummary):
    rosterCounts: dict[RosterStatus, int]


class TeamCap(ApiModel):
    teamId: int
    season: int
    salaryCapCents: int | None
    activeRosterCapCents: int
    ltirCapCents: int
    minorsCapCents: int
    totalCommitmentsCents: int
    capSpaceCents: int | None
    calculationStatus: Literal["ESTIMATE", "AUTHORITATIVE"]
