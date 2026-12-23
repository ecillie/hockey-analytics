"""Typed API failures preserving the public error envelope."""

from app.api.errors.common import ApiProblem


class TeamNotFound(ApiProblem):
    def __init__(self, *, team_id: int) -> None:
        self.team_id = team_id
        super().__init__(status=404, code="TEAM_NOT_FOUND", message="Team not found.")


class CapUnavailable(ApiProblem):
    def __init__(self, *, season: int) -> None:
        self.season = season
        super().__init__(
            status=503,
            code="SEASONS_UNAVAILABLE",
            message="Season cap data is unavailable.",
        )
