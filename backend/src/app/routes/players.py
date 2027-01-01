from fastapi import APIRouter

from app.api.domain import PlayerQuery, PlayerSort, SortOrder
from app.api.errors.players import InvalidComparisonIds, InvalidComparisonSelection
from app.api.params.query import (
    OptionalSeason,
    PageNumber,
    PageSize,
    PlayerId,
    PlayerSearch,
    Season,
    TeamFilter,
)
from app.api.schemas.comparison import CompareResponse
from app.api.schemas.players import (
    HockeyValue,
    HockeyValueHistoryPoint,
    PaginatedPlayers,
    PlayerIdentity,
    PlayerStats,
    Position,
    SeasonHistoryRow,
)
from app.api.schemas.teams import RosterStatus
from app.routes.dependencies import API_PREFIX, Service


def create_players_router() -> APIRouter:
    router = APIRouter(prefix=API_PREFIX)

    @router.get("/players", response_model=PaginatedPlayers)
    def players(
        service: Service,
        season: OptionalSeason = None,
        team: TeamFilter = None,
        position: Position | None = None,
        rosterStatus: RosterStatus | None = None,
        search: PlayerSearch = None,
        sort: PlayerSort = "hockeyValue",
        order: SortOrder = "desc",
        page: PageNumber = 1,
        pageSize: PageSize = 25,
    ):
        selected = season if season is not None else service.current_season()
        return service.players(
            PlayerQuery(
                season=selected,
                team=team,
                position=position.value if position is not None else None,
                roster_status=rosterStatus.value if rosterStatus is not None else None,
                search=search,
                sort=sort,
                order=order,
                page=page,
                page_size=pageSize,
            )
        )

    @router.get("/players/compare", response_model=CompareResponse)
    def compare_players(service: Service, ids: str, season: Season):
        try:
            player_ids = [
                int(value.strip()) for value in ids.split(",") if value.strip()
            ]
        except ValueError as exc:
            raise InvalidComparisonIds() from exc
        if (
            len(player_ids) < 2
            or len(player_ids) > 4
            or any(value <= 0 for value in player_ids)
            or len(set(player_ids)) != len(player_ids)
        ):
            raise InvalidComparisonSelection()
        return service.compare(player_ids, season)

    @router.get("/players/{player_id}", response_model=PlayerIdentity)
    def player(service: Service, player_id: PlayerId):
        return service.player_identity(player_id)

    @router.get("/players/{player_id}/stats", response_model=PlayerStats)
    def player_stats(service: Service, player_id: PlayerId, season: Season):
        return service.player_stats(player_id, season)

    @router.get("/players/{player_id}/seasons", response_model=list[SeasonHistoryRow])
    def player_seasons(service: Service, player_id: PlayerId):
        return service.player_seasons(player_id)

    @router.get(
        "/players/{player_id}/value/history",
        response_model=list[HockeyValueHistoryPoint],
    )
    def value_history(service: Service, player_id: PlayerId):
        return service.value_history(player_id)

    @router.get("/players/{player_id}/value", response_model=HockeyValue)
    def hockey_value(
        service: Service, player_id: PlayerId, season: OptionalSeason = None
    ):
        return service.hockey_value(player_id, season)

    return router
