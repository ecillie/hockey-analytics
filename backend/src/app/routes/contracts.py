from fastapi import APIRouter

from app.api.params.query import PlayerId, Season, TeamId
from app.api.schemas.contracts import Contract, TeamContractsResponse
from app.routes.dependencies import API_PREFIX, Service


def create_contracts_router() -> APIRouter:
    router = APIRouter(prefix=API_PREFIX)

    @router.get("/players/{player_id}/contract", response_model=Contract | None)
    def contract(service: Service, player_id: PlayerId):
        return service.contract(player_id)

    @router.get("/teams/{team_id}/contracts", response_model=TeamContractsResponse)
    def team_contracts(service: Service, team_id: TeamId, season: Season):
        return service.team_contracts(team_id, season)

    return router
