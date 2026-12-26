from typing import Annotated

from fastapi import Path, Query

type PlayerId = Annotated[int, Path(gt=0)]
type TeamId = Annotated[int, Path(gt=0)]
type Season = Annotated[int, Query(ge=1900, le=2200)]
type OptionalSeason = Annotated[int | None, Query(ge=1900, le=2200)]

type TeamFilter = Annotated[str | None, Query(min_length=2, max_length=4)]
type PlayerSearch = Annotated[str | None, Query(max_length=120)]
type PageNumber = Annotated[int, Query(ge=1)]
type PageSize = Annotated[int, Query(ge=1, le=100)]
type SearchQuery = Annotated[str, Query(min_length=2, max_length=120)]
type SearchLimit = Annotated[int, Query(ge=1, le=20)]
