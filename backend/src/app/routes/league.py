from fastapi import APIRouter

from app.api.errors.league import InvalidSearchQuery, InvalidSearchTypes
from app.api.params.query import (
    PageSize,
    SearchLimit,
    SearchQuery,
    Season,
    TeamFilter,
)
from app.api.schemas.league import OverviewResponse, SearchResponse, SeasonInfo
from app.api.schemas.players import PlayerSummary, Position
from app.routes.dependencies import API_PREFIX, Service


def create_league_router() -> APIRouter:
    router = APIRouter(prefix=API_PREFIX)

    @router.get("/seasons", response_model=SeasonInfo)
    def seasons(service: Service):
        return service.seasons()

    @router.get("/rankings/hockey-value", response_model=list[PlayerSummary])
    def hockey_value_leaders(
        service: Service,
        season: Season,
        position: Position | None = None,
        team: TeamFilter = None,
        limit: PageSize = 10,
    ):
        return service.leaders(
            season, position.value if position else None, team, limit
        )

    @router.get("/search", response_model=SearchResponse)
    def search(
        service: Service,
        q: SearchQuery,
        types: str = "player,team",
        limit: SearchLimit = 8,
    ):
        q = q.strip()
        if len(q) < 2:
            raise InvalidSearchQuery()
        requested = [value.strip() for value in types.split(",") if value.strip()]
        invalid = sorted(set(requested) - {"player", "team"})
        if not requested or invalid:
            raise InvalidSearchTypes()
        return service.search(q, requested, limit)

    @router.get("/overview", response_model=OverviewResponse)
    def overview(service: Service, season: Season):
        return service.overview(season)

    return router
