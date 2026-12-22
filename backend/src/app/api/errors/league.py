"""Typed API failures preserving the public error envelope."""

from app.api.errors.common import ApiProblem


class SeasonsUnavailable(ApiProblem):
    def __init__(self) -> None:
        super().__init__(
            status=503, code="SEASONS_UNAVAILABLE", message="No seasons are configured."
        )


class InvalidSeason(ApiProblem):
    def __init__(self, *, season: int) -> None:
        self.season = season
        super().__init__(
            status=400,
            code="INVALID_SEASON",
            message="The requested season is not available.",
            details={"season": ["Unknown season."]},
        )


class InvalidSearchQuery(ApiProblem):
    def __init__(self) -> None:
        super().__init__(
            status=400,
            code="INVALID_REQUEST",
            message="The request parameters are invalid.",
            details={
                "q": [
                    "Search queries must contain at least two non-whitespace characters."
                ]
            },
        )


class InvalidSearchTypes(ApiProblem):
    def __init__(self) -> None:
        super().__init__(
            status=400,
            code="INVALID_SEARCH_TYPES",
            message="Search types must be player or team.",
            details={"types": ["Use player, team, or both."]},
        )
