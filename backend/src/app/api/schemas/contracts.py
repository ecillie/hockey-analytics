"""Contract schemas."""

from datetime import date
from typing import Literal

from app.api.schemas.common import ApiModel
from app.api.schemas.players import PlayerIdentity
from app.api.schemas.teams import TeamSummary


class ContractSeason(ApiModel):
    season: int
    owningTeam: TeamSummary | None
    baseSalaryCents: int | None
    signingBonusCents: int | None
    performanceBonusCents: int | None
    totalCashCents: int | None
    capHitCents: int
    capPercentage: float | None
    isSlide: bool


class Contract(ApiModel):
    id: int
    playerId: int
    signingTeam: TeamSummary | None
    signedOn: date | None
    startSeason: int
    endSeason: int
    termYears: int
    contractType: str | None
    expiryStatus: Literal["RFA", "UFA"] | None
    totalValueCents: int | None
    averageValueCents: int | None
    isEntryLevel: bool
    seasons: list[ContractSeason]


class TeamContractRow(ApiModel):
    player: PlayerIdentity
    contract: Contract
    season: ContractSeason


class TeamContractsResponse(ApiModel):
    team: TeamSummary
    season: int
    contracts: list[TeamContractRow]
