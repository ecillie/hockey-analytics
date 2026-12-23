from fastapi import APIRouter

from app.api.schemas.health import HealthResponse
from app.routes.dependencies import API_PREFIX, Service


def create_health_router() -> APIRouter:
    router = APIRouter(prefix=API_PREFIX)

    @router.get("/health", response_model=HealthResponse)
    def health(service: Service):
        service.check_health()
        return {"status": "ok"}

    return router
