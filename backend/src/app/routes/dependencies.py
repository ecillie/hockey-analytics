from collections.abc import Generator
from typing import Annotated

from fastapi import Depends, Request

from app.api.errors.common import DatabaseUnavailable
from app.api.service import TradeValueService
from app.queries.repository import SqlApiRepository

API_PREFIX = "/api"


def get_service(request: Request) -> Generator[TradeValueService, None, None]:
    resources = getattr(request.app.state, "database", None)
    if resources is None:
        raise DatabaseUnavailable()
    with resources.sessions() as session:
        yield TradeValueService(repository=SqlApiRepository(session=session))


type Service = Annotated[TradeValueService, Depends(get_service)]
