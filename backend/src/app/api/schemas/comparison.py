"""Player comparison schemas."""

from app.api.schemas.common import ApiModel
from app.api.schemas.contracts import Contract
from app.api.schemas.players import HockeyValue, PlayerIdentity, PlayerStats


class CompareRow(ApiModel):
    player: PlayerIdentity
    stats: PlayerStats
    value: HockeyValue | None
    contract: Contract | None


class CompareResponse(ApiModel):
    season: int
    players: list[CompareRow]
