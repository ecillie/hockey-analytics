from fastapi import APIRouter

from app.api.schemas.common import ErrorResponse
from app.routes.contracts import create_contracts_router
from app.routes.health import create_health_router
from app.routes.league import create_league_router
from app.routes.players import create_players_router
from app.routes.teams import create_teams_router


def create_router() -> APIRouter:
    router = APIRouter(
        responses={
            400: {"model": ErrorResponse, "description": "Invalid request"},
            404: {"model": ErrorResponse, "description": "Resource not found"},
            500: {"model": ErrorResponse, "description": "Internal API error"},
            503: {
                "model": ErrorResponse,
                "description": "Database unavailable",
            },
        },
    )
    router.include_router(create_health_router())
    router.include_router(create_players_router())
    router.include_router(create_teams_router())
    router.include_router(create_contracts_router())
    router.include_router(create_league_router())
    return router
