from fastapi import APIRouter

from app.api.params.query import Season, TeamId
from app.api.schemas.players import TeamRosterResponse
from app.api.schemas.teams import RosterStatus, Team, TeamCap, TeamSummary
from app.routes.dependencies import API_PREFIX, Service


def create_teams_router() -> APIRouter:
    router = APIRouter(prefix=API_PREFIX)

    @router.get("/teams", response_model=list[TeamSummary])
    def teams(service: Service):
        return service.teams()

    @router.get("/teams/{team_id}", response_model=Team)
    def team(service: Service, team_id: TeamId):
        return service.team(team_id)

    @router.get("/teams/{team_id}/roster", response_model=TeamRosterResponse)
    def roster(
        service: Service,
        team_id: TeamId,
        season: Season,
        status: RosterStatus | None = None,
    ):
        return service.roster(team_id, season, status.value if status else None)

    @router.get("/teams/{team_id}/cap", response_model=TeamCap)
    def team_cap(service: Service, team_id: TeamId, season: Season):
        return service.team_cap(team_id, season)

    return router
